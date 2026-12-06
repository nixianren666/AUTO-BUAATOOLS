"""i北航原生认证、JYDSIGN 一步签到及跨模块逻辑缺陷修复全合成回归测试（0 外网请求）。"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import socket
import struct
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from cryptography.hazmat.primitives import padding as sym_padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from core import operations, school_traffic
from core.boya_client import BoyaClient, BoyaSessionExpired
from core.boya_crypto import BykcCrypto
from core.domain import CHINA, trusted_url
from core.ibuaa import (
    FRAME_ENCRYPTED,
    FRAME_PLAIN,
    IbuaaAccountClient,
    IbuaaInvalidResponse,
    IbuaaReauthError,
    IbuaaRejected,
    SIGNIN_OAUTH_URL,
    aes_decrypt,
    aes_encrypt,
    decode_frame,
    encode_frame,
    fnv1a,
    parse_message,
    pb_blob,
    pb_uint,
    reset_shared_corp_config_cache,
    zlib_compress,
    zlib_decompress_bounded,
)
from core.iclass import IclassClient, IclassSessionExpired, compute_jydsign
from core.regular_policy import regular_read_failed
from core.scheduler import SigninScheduler
from core.td_client import DEVICES, TDClient, TDPreSendError, TDUncertain
from core.td_scheduler import TDEngine
from core.td_store import TDStore, owner_key


def _make_corp_rsa_pair():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_der = priv.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return priv, base64.b64encode(pub_der).decode("ascii")


def _rsa_decrypt_chunked(priv, ciphertext: bytes) -> bytes:
    chunk_size = priv.key_size // 8
    out = bytearray()
    for i in range(0, len(ciphertext), chunk_size):
        out.extend(priv.decrypt(ciphertext[i : i + chunk_size], asym_padding.PKCS1v15()))
    return bytes(out)


class FakeIbuaaServer:
    """完全内存化的 i北航服务端合成模拟器（覆盖 conf / 5006 / 3004 / 10 / 2251 / 131）。"""

    def __init__(self, priv, pub_b64):
        self.priv = priv
        self.pub_b64 = pub_b64
        self.corp_id = 1970325123456
        self.user_id = 168885123456
        self.tgt = b"synthetic-tgt-opaque"
        self.tgt_key = b"1234567890abcdef"
        self.session_key = b"fedcba0987654321"
        self.st_blob = b"synthetic-st-blob"
        self.hkey = b"hkey-0123456789a"
        self.session_ticket = b"sess-ticket-01"
        self.reject_131_code = 0
        self.reject_3004_code = 0
        self.reject_5006_code = 0
        self.calls = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path, request.headers.get("cgi_name", "")))
        if path == "/wework_admin/client_corp_conf":
            cert_payload = json.dumps({"content": f"foo=bar&corprsa={self.pub_b64}"})
            return httpx.Response(
                200,
                json={"corp_id": self.corp_id, "login_type": {"certificateinfo": cert_payload}},
            )

        marker, hdr_raw, body_raw = decode_frame(request.content)
        cgi_name = request.headers.get("cgi_name", "")

        if path == "/cgi-bin/unkey":
            hdr = parse_message(hdr_raw)
            cmd = hdr[5][1]
            req_fields = parse_message(body_raw)

            if cmd == 5006:
                if self.reject_5006_code:
                    reply = pb_blob(1, pb_uint(1, self.reject_5006_code & 0xFFFFFFFF)) + pb_blob(2, b"")
                    return httpx.Response(200, content=encode_frame(FRAME_PLAIN, pb_uint(5, 5006), reply))
                plain = _rsa_decrypt_chunked(self.priv, req_fields[1][1])
                login_req = parse_message(plain)
                resp_key = login_req[4][1]
                login_info = pb_uint(1, self.user_id) + pb_blob(2, self.tgt) + pb_blob(3, self.tgt_key)
                enc_reply = aes_encrypt(resp_key, pb_blob(1, login_info))
                reply = pb_blob(1, pb_uint(1, 0)) + pb_blob(2, pb_blob(1, enc_reply))
                return httpx.Response(200, content=encode_frame(FRAME_PLAIN, pb_uint(5, 5006), reply))

            if cmd == 3004:
                if self.reject_3004_code:
                    reply = pb_blob(1, pb_uint(1, self.reject_3004_code & 0xFFFFFFFF)) + pb_blob(2, b"")
                    return httpx.Response(200, content=encode_frame(FRAME_PLAIN, pb_uint(5, 3004), reply))
                _ = aes_decrypt(self.tgt_key, req_fields[2][1])
                st_clear = pb_blob(1, self.session_key) + pb_blob(2, self.st_blob) + pb_blob(3, self.session_ticket)
                enc_st = aes_encrypt(self.tgt_key, st_clear)
                reply = pb_blob(1, pb_uint(1, 0)) + pb_blob(2, pb_blob(1, enc_st))
                return httpx.Response(200, content=encode_frame(FRAME_PLAIN, pb_uint(5, 3004), reply))

            if cmd == 10:
                clear = aes_decrypt(self.session_key, req_fields[2][1])
                challenge = parse_message(clear)[2][1]
                hkey_clear = pb_uint(1, challenge + 1) + pb_blob(3, self.hkey)
                enc_hkey = aes_encrypt(self.session_key, hkey_clear)
                reply = pb_blob(1, pb_uint(1, 0)) + pb_blob(2, pb_blob(1, enc_hkey))
                return httpx.Response(200, content=encode_frame(FRAME_PLAIN, pb_uint(5, 10), reply))

        if path in ("/cgi-bin/key", "/cgi-bin/"):
            assert marker == FRAME_ENCRYPTED
            hdr = parse_message(aes_decrypt(self.hkey, hdr_raw))
            cmd = hdr[5][1]
            body = aes_decrypt(self.session_key, body_raw)
            if hdr.get(13, ("uint", 0))[1]:
                body = zlib_decompress_bounded(body)
            _ = parse_message(body)

            if cmd == 2251:
                inner = pb_blob(1, pb_uint(1, 0))
                resp_hdr = aes_encrypt(self.hkey, pb_uint(5, 2251) + pb_uint(7, 0))
                resp_body = aes_encrypt(self.session_key, inner)
                return httpx.Response(200, content=encode_frame(FRAME_ENCRYPTED, resp_hdr, resp_body))

            if cmd == 131:
                if self.reject_131_code:
                    inner = pb_blob(1, pb_uint(1, self.reject_131_code & 0xFFFFFFFF))
                    resp_hdr = aes_encrypt(self.hkey, pb_uint(5, 131) + pb_uint(7, 0))
                    resp_body = aes_encrypt(self.session_key, inner)
                    return httpx.Response(200, content=encode_frame(FRAME_ENCRYPTED, resp_hdr, resp_body))
                callback = "https://iclass.buaa.edu.cn:8346/?type=jumpMyCenter&code=SYNTHETIC_OAUTH_CODE_999#/MyCenter"
                auth_msg = pb_blob(1, callback) + pb_uint(2, 1)
                inner = pb_blob(1, pb_uint(1, 0)) + pb_blob(2, auth_msg)
                compressed = zlib_compress(inner)
                resp_hdr = aes_encrypt(self.hkey, pb_uint(5, 131) + pb_uint(7, 0) + pb_uint(10, 1))
                resp_body = aes_encrypt(self.session_key, compressed)
                return httpx.Response(200, content=encode_frame(FRAME_ENCRYPTED, resp_hdr, resp_body))

        raise AssertionError(f"Unexpected iBUAA path={path} cgi={cgi_name}")


class IbuaaProtocolAndMutualExclusionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        reset_shared_corp_config_cache()
        self.previous = operations.ledger
        operations.ledger = operations.OperationLedger()
        self.priv, self.pub_b64 = _make_corp_rsa_pair()
        self.server = FakeIbuaaServer(self.priv, self.pub_b64)
        self.client = IbuaaAccountClient(
            operation_user="fixture-student",
            credentials_provider=lambda: ("fixture-student", "fixture password "),
        )
        self.client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.server.handle),
            trust_env=False,
        )

    async def asyncTearDown(self):
        reset_shared_corp_config_cache()
        await self.client.close()
        operations.ledger.db.close()
        operations.ledger = self.previous

    def test_crypto_and_wire_roundtrip_and_domain_trust(self):
        key = b"0123456789abcdef"
        env = aes_encrypt(key, b"hello-ibuaa")
        self.assertEqual(aes_decrypt(key, env), b"hello-ibuaa")
        # 篡改密文或校验和必须报错
        corrupted = bytearray(env)
        corrupted[-1] ^= 0xFF
        with self.assertRaises(IbuaaInvalidResponse):
            aes_decrypt(key, bytes(corrupted))
        self.assertEqual(zlib_decompress_bounded(zlib_compress(b"abc" * 50)), b"abc" * 50)
        self.assertEqual(trusted_url("https://qywx.buaa.edu.cn/wework_admin/client_corp_conf"),
                         "https://qywx.buaa.edu.cn/wework_admin/client_corp_conf")
        with self.assertRaises(ValueError):
            trusted_url("https://qywx.buaa.edu.cn:8346/foo")

    async def test_full_ibuaa_login_oauth_and_mutual_exclusion_ladder(self):
        code1 = await self.client.acquire_iclass_oauth_code(SIGNIN_OAUTH_URL)
        self.assertEqual(code1, "SYNTHETIC_OAUTH_CODE_999")
        # 不得向腾讯域名发起真实 HTTP 请求
        self.assertTrue(all("weixin" not in p for _, p, _ in self.server.calls))
        first_5006 = sum(1 for _, _, cgi in self.server.calls if cgi == "ad_domain_login_task")
        self.assertEqual(first_5006, 1)

        # 再次取 code 直接复用内存会话，不再发 5006 或 3004
        self.server.calls.clear()
        code2 = await self.client.acquire_iclass_oauth_code(SIGNIN_OAUTH_URL)
        self.assertEqual(code2, "SYNTHETIC_OAUTH_CODE_999")
        self.assertEqual([cgi for _, _, cgi in self.server.calls], ["check_oauth2"])

        # 场景A：131 被拒但 TGT 仍有效 -> 通过 3004->10->2251 续期并重试 131 成功（不发 5006）
        self.server.calls.clear()
        call_count = {"n": 0}
        orig_handle = self.server.handle
        def reject_first_131(request):
            if request.headers.get("cgi_name") == "check_oauth2":
                call_count["n"] += 1
                self.server.reject_131_code = -1001 if call_count["n"] == 1 else 0
            return orig_handle(request)
        await self.client._client.aclose()
        self.client._client = httpx.AsyncClient(transport=httpx.MockTransport(reject_first_131), trust_env=False)
        code3 = await self.client.acquire_iclass_oauth_code(SIGNIN_OAUTH_URL)
        self.assertEqual(code3, "SYNTHETIC_OAUTH_CODE_999")
        self.assertNotIn("ad_domain_login_task", [c for _, _, c in self.server.calls])
        self.assertIn("get_st", [c for _, _, c in self.server.calls])

        # 场景B：Windows 同端互斥（131 拒且第一次 3004 拒）-> 仅走 5006 重建原生会话
        self.server.calls.clear()
        call_count["n"] = 0
        st_count = {"n": 0}
        def reject_131_and_3004(request):
            cgi = request.headers.get("cgi_name")
            if cgi == "check_oauth2":
                call_count["n"] += 1
                self.server.reject_131_code = -1002 if call_count["n"] == 1 else 0
            elif cgi == "get_st":
                st_count["n"] += 1
                self.server.reject_3004_code = -2001 if st_count["n"] == 1 else 0
            return orig_handle(request)
        await self.client._client.aclose()
        self.client._client = httpx.AsyncClient(transport=httpx.MockTransport(reject_131_and_3004), trust_env=False)
        code4 = await self.client.acquire_iclass_oauth_code(SIGNIN_OAUTH_URL)
        self.assertEqual(code4, "SYNTHETIC_OAUTH_CODE_999")
        self.assertIn("ad_domain_login_task", [c for _, _, c in self.server.calls])

        # 场景C：5006 被拒 -> 抛出 IbuaaReauthError，绝不伪装 CAS 密码失效
        self.client.clear_session()
        self.server.reject_5006_code = -2006
        await self.client._client.aclose()
        self.client._client = httpx.AsyncClient(transport=httpx.MockTransport(self.server.handle), trust_env=False)
        with self.assertRaises(IbuaaReauthError):
            await self.client.acquire_iclass_oauth_code(SIGNIN_OAUTH_URL)


class JydsignDirectSigninTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        reset_shared_corp_config_cache()
        self.previous = operations.ledger
        operations.ledger = operations.OperationLedger()
        self.current = datetime(2026, 12, 6, 8, 59, 50)
        self.wall_clock = patch("core.operations.time.time", lambda: self.current.replace(tzinfo=CHINA).timestamp())
        self.wall_clock.start()
        self.client = IclassClient()
        self.client.operation_user = "fixture-student"
        self.client.user_id = "uid-888"
        self.client.session_id = "sess-888"
        self.client.clock = lambda: self.current
        self.oauth_calls = 0
        async def acquire_code(_url):
            self.oauth_calls += 1
            return f"OAUTH_SECRET_CODE_{self.oauth_calls}"
        self.client.ibuaa = SimpleNamespace(
            operation_user="fixture-student",
            credentials_provider=lambda: ("fixture-student", "pw"),
            acquire_iclass_oauth_code=acquire_code,
        )
        async def get_classes():
            return [{
                "courseSchedId": "5001",
                "classBeginTime": "2026-12-06 09:00:00",
                "classEndTime": "2026-12-06 10:00:00",
                "signStatus": 0,
            }]
        self.client.get_today_classes = get_classes

    async def asyncTearDown(self):
        reset_shared_corp_config_cache()
        await self.client.close()
        operations.ledger.db.close()
        operations.ledger = self.previous
        self.wall_clock.stop()

    def test_jydsign_hmac_sha256_vector(self):
        secret = "0123456789abcdef0123456789abcdef"
        taskid = "task-xyz-001"
        nonce = "Ab12Cd34"
        expected = hmac.new(
            secret.encode(),
            b"JYDSIGNtask-xyz-001Ab12Cd34stu_scan_sign",
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(compute_jydsign(secret, taskid, nonce), expected)

    async def test_401_get_sign_secret_refreshes_session_once_and_signs_without_secret_logs(self):
        secret_calls = {"n": 0}
        scan_requests = []
        async def fake_login_iclass():
            self.client.user_id = "uid-888"
            self.client.session_id = "sess-refreshed"
            return True
        self.client.login_iclass = fake_login_iclass

        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/get_timestamp.action"):
                ts = str(int(self.current.replace(tzinfo=CHINA).timestamp() * 1000))
                return httpx.Response(200, json={"timestamp": ts})
            if request.url.path.endswith("/get_sign_secret.action"):
                secret_calls["n"] += 1
                if secret_calls["n"] == 1:
                    return httpx.Response(401, json={"STATUS": "401"})
                self.assertEqual(request.headers.get("sessionId"), "sess-refreshed")
                return httpx.Response(200, json={
                    "STATUS": "0",
                    "taskid": "SENSITIVE_TASKID_ABC",
                    "signSecret": "SENSITIVE_SECRET_0123456789ABCDE",
                    "expire": 60,
                })
            if request.url.path == "/app/course/stu_scan_sign.action":
                scan_requests.append(request)
                # 验证 UBAA scan.rs 允许 result 为 None（仅返回 STATUS=0）也能判定成功
                return httpx.Response(200, json={"STATUS": "0"})
            raise AssertionError(f"Unexpected {request.url}")

        self.client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False)
        with self.assertLogs("buaa_signin", level="DEBUG") if False else patch("logging.Logger._log") as log_spy:
            ok, msg = await self.client.perform_signin("5001")
        self.assertTrue(ok, msg)
        self.assertEqual(secret_calls["n"], 2)
        self.assertEqual(len(scan_requests), 1)
        params = dict(scan_requests[0].url.params)
        self.assertEqual(params["courseSchedId"], "5001")
        self.assertEqual(params["id"], "uid-888")
        self.assertEqual(params["taskid"], "SENSITIVE_TASKID_ABC")
        self.assertEqual(
            params["signature"],
            compute_jydsign("SENSITIVE_SECRET_0123456789ABCDE", "SENSITIVE_TASKID_ABC", params["nonce"]),
        )
        # 确保没有把 code / taskid / signSecret / signature 输出到任何日志
        rendered_logs = " ".join(str(call) for call in log_spy.call_args_list)
        for sensitive in ("OAUTH_SECRET_CODE", "SENSITIVE_TASKID_ABC", "SENSITIVE_SECRET_0123456789ABCDE", params["signature"]):
            self.assertNotIn(sensitive, rendered_logs)

    async def test_302_and_500_from_stu_scan_sign_mark_failed_not_uncertain(self):
        for status_code, headers in (
            (302, {"Location": "https://sso.buaa.edu.cn/login"}),
            (500, {}),
        ):
            operations.ledger.db.execute("DELETE FROM operations")
            operations.ledger.db.commit()
            self.client.user_id, self.client.session_id = "uid-888", "sess-888"

            def handle(request: httpx.Request, code=status_code, hdrs=headers) -> httpx.Response:
                if request.url.path.endswith("/get_timestamp.action"):
                    ts = str(int(self.current.replace(tzinfo=CHINA).timestamp() * 1000))
                    return httpx.Response(200, json={"timestamp": ts})
                if request.url.path.endswith("/get_sign_secret.action"):
                    return httpx.Response(200, json={
                        "STATUS": "0",
                        "taskid": "task-1",
                        "signSecret": "0123456789abcdef0123456789abcdef",
                    })
                return httpx.Response(code, headers=hdrs)

            if self.client._client:
                await self.client._client.aclose()
            self.client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False)
            ok, _ = await self.client.perform_signin("5001")
            self.assertFalse(ok)
            record = self.client.signin_record("5001")
            self.assertIsNotNone(record)
            self.assertEqual(record[0], "failed")


class CrossModuleBugFixesTests(unittest.IsolatedAsyncioTestCase):
    async def test_boya_302_redirect_triggers_session_expired_and_failed_not_uncertain(self):
        previous = operations.ledger
        operations.ledger = operations.OperationLedger()
        crypto = BykcCrypto()
        client = BoyaClient("direct", token="old-boya-token")
        client.operation_user = "fixture-boya-user"
        client.http_client.close()
        client.http_client = httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(302, headers={"Location": "https://sso.buaa.edu.cn/login"})),
            trust_env=False,
        )
        try:
            with patch("core.boya_client.BykcCrypto", return_value=crypto):
                with self.assertRaises(BoyaSessionExpired):
                    client.call("choseCourse", {"courseId": 1001})
            self.assertIsNone(client.token)
            states = [row[0] for row in operations.ledger.db.execute("SELECT state FROM operations")]
            self.assertTrue(all(st == "failed" for st in states))
            self.assertNotIn("uncertain", states)
        finally:
            client.close()
            operations.ledger.db.close()
            operations.ledger = previous

    def test_td_connect_failure_does_not_lock_uncertain_or_disable_enabled(self):
        class RefusedSocket:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def settimeout(self, value): pass
            def connect(self, target): raise ConnectionRefusedError("synthetic offline")
            def sendall(self, data): raise AssertionError("Must not send bytes")

        with self.assertRaises(TDPreSendError) as caught:
            TDClient(lambda *a: RefusedSocket()).request(80, b"{}", lambda: True)
        self.assertIsInstance(caught.exception, TDUncertain)

        import io
        from PIL import Image

        def _jpeg(color="navy"):
            s = io.BytesIO()
            Image.new("RGB", (120, 90), color).save(s, "JPEG")
            return s.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            store = TDStore(Path(tmp))
            try:
                user = "90101"
                now_dt = datetime(2026, 10, 19, 8, 0, 0, tzinfo=CHINA)
                store.configure(user, {
                    "campus": "学院路", "target": 32, "daily_limit": 3,
                    "start": "2026-10-01", "end": "2026-12-31",
                    "semester_start": "2026-09-01", "semester_end": "2027-01-31",
                    "confirmed": True, "weekdays": list(range(7)), "closed_dates": [],
                })
                img_a = store.add_image(user, _jpeg("navy"))["id"]
                img_b = store.add_image(user, _jpeg("teal"))["id"]
                store.create_group(user, img_a, img_b, "Synthetic g1", True)
                lic = SimpleNamespace(
                    status=lambda u: {
                        "active": True,
                        "status": "active",
                        "expires_epoch": now_dt.timestamp() + 86400,
                        "expires_at": "2099-12-31T23:59:59+08:00",
                    },
                    close=lambda: None,
                )
                client = SimpleNamespace(check=lambda *a: (_ for _ in ()).throw(TDPreSendError("offline")))
                engine = TDEngine(
                    store,
                    lambda u: SimpleNamespace(username=u, removed=False),
                    lambda *a, **k: None,
                    client,
                    lambda: now_dt,
                    licensing=lic,
                    schedule_delay=lambda m: 0,
                )
                engine.toggle(user, True)
                engine.tick(user)
                job = store.job(owner_key(user), now_dt.date().isoformat())
                profile = store.profile(owner_key(user))
                self.assertEqual(job["state"], "idle")
                self.assertEqual(job["attempted"], 0)
                self.assertTrue(profile["enabled"])
            finally:
                store.db.close()

    async def test_scheduler_checks_cached_classes_during_read_backoff_and_reconnects_on_expiry(self):
        now_dt = datetime(2026, 12, 6, 8, 56, 0)
        sign_calls = []
        reconnect_calls = []

        class FakeClient:
            session_id = "sess-ok"
            actual_sign_posts = 0
            def is_authenticated(self): return True
            def signin_record(self, cid): return None
            async def get_today_classes(self):
                raise AssertionError("Should skip remote refresh while in read backoff")
            async def perform_signin(self, cid, guard=None):
                sign_calls.append(cid)
                if len(sign_calls) == 1:
                    raise IclassSessionExpired("expired")
                return True, "签到成功"

        account = SimpleNamespace(
            username="fixture-sched",
            name="Fixture",
            removed=False,
            maintenance=False,
            auth_requires_input=False,
            auth_epoch=1,
            auto_checkin=True,
            client=FakeClient(),
            last_classes=[{
                "courseSchedId": "7001",
                "classBeginTime": "2026-12-06 09:00:00",
                "classEndTime": "2026-12-06 10:00:00",
                "signStatus": "0",
            }],
            regular_health={"stale": True},
            regular_background_retry_at=0.0,
            regular_background_consecutive_failures=0,
            regular_background_lock=asyncio.Lock(),
        )
        regular_read_failed(account)

        async def fake_reconnect(acc):
            reconnect_calls.append(acc.username)
            return True

        sched = SigninScheduler(
            lambda: [{"username": account.username, "name": account.name, "client": account.client, "account": account}],
            reconnect_account=fake_reconnect,
        )
        sched.clock = lambda: now_dt
        sched.planned_targets[(account.username, "7001", now_dt.date().isoformat())] = now_dt - timedelta(seconds=1)

        await sched.tick()
        self.assertEqual(sign_calls, ["7001"])
        self.assertEqual(reconnect_calls, ["fixture-sched"])

    async def test_api_signin_returns_structured_json_instead_of_500_on_exception(self):
        from server import app as backend
        acc = backend.AccountState("fixture-api-user", remember=False, auto_checkin=False)
        acc.client.user_id = "uid"
        acc.client.session_id = "sid"
        acc.client.perform_signin = AsyncMock(side_effect=IclassSessionExpired("expired"))
        try:
            with patch.dict(backend.accounts, {acc.username: acc}, clear=True):
                resp = await backend.perform_signin(backend.SigninRequest(course_id="5001", username=acc.username))
            self.assertFalse(resp["success"])
            self.assertIn("过期", resp["message"])

            acc.client.perform_signin = AsyncMock(side_effect=RuntimeError("boom"))
            with patch.dict(backend.accounts, {acc.username: acc}, clear=True):
                resp2 = await backend.perform_signin(backend.SigninRequest(course_id="5001", username=acc.username))
            self.assertFalse(resp2["success"])
            self.assertIn("RuntimeError", resp2["message"])
        finally:
            await acc.client.close()
            await acc.ibuaa.close()
            acc.boya_client.close()


if __name__ == "__main__":
    unittest.main()
