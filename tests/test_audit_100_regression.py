"""100 维深度审计新发现边界缺陷专项回归测试（全合成、0 外网请求）。"""

import asyncio
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from core import operations
from core.cas import CasParser
from core.cas_transport import CasCaptchaRequired, CasFlowError, follow_auth_response_sync
from core.domain import CHINA
from core.ibuaa import IbuaaAccountClient, SIGNIN_OAUTH_URL, reset_shared_corp_config_cache
from core.iclass import IclassClient, IclassSessionExpired
from core.school_traffic import SchoolTrafficPaused
from core.webvpn import to_webvpn_url
from tests.test_ibuaa_and_jydsign import FakeIbuaaServer, _make_corp_rsa_pair


class Audit100EdgeRegressions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset_shared_corp_config_cache()

    def tearDown(self):
        reset_shared_corp_config_cache()

    def test_sso_http_401_with_image_captcha_raises_captcha_required(self):
        html_401_captcha = (
            '<html><body>'
            '<div id="errorDiv">验证码错误或已失效</div>'
            '<form id="fm1"><input type="hidden" name="execution" value="e1s1"/></form>'
            '<script>config.captcha = { type: "image", id: "cap-401-xyz" };</script>'
            '</body></html>'
        )
        req = httpx.Request("POST", "https://sso.buaa.edu.cn/login")
        resp = httpx.Response(401, text=html_401_captcha, request=req)
        client = httpx.Client(transport=httpx.MockTransport(lambda r: resp), trust_env=False)
        try:
            with self.assertRaises(CasCaptchaRequired) as caught:
                follow_auth_response_sync(resp, client, "direct")
            self.assertEqual(caught.exception.captcha, ("image", "cap-401-xyz"))
        finally:
            client.close()

    def test_sso_http_401_without_captcha_or_error_banner_keeps_cas_flow_error(self):
        req = httpx.Request("POST", "https://sso.buaa.edu.cn/login")
        resp = httpx.Response(401, text="<html><body>Unauthorized</body></html>", request=req)
        client = httpx.Client(transport=httpx.MockTransport(lambda r: resp), trust_env=False)
        try:
            with self.assertRaises(CasFlowError):
                follow_auth_response_sync(resp, client, "direct")
        finally:
            client.close()

    async def test_webvpn_302_and_200_cas_html_on_stu_scan_sign_mark_failed_not_uncertain(self):
        prev = operations.ledger
        operations.ledger = operations.OperationLedger()
        now_dt = datetime(2026, 12, 6, 8, 59, 50)
        wall = patch("core.operations.time.time", lambda: now_dt.replace(tzinfo=CHINA).timestamp())
        wall.start()
        client = IclassClient(mode="webvpn")
        client.operation_user = "fixture-webvpn-user"
        client.clock = lambda: now_dt
        client.ibuaa = SimpleNamespace(
            operation_user="fixture-webvpn-user",
            credentials_provider=lambda: ("fixture-webvpn-user", "pw"),
            acquire_iclass_oauth_code=AsyncMock(return_value="oauth-code-1"),
        )
        async def get_classes():
            return [{
                "courseSchedId": "8001",
                "classBeginTime": "2026-12-06 09:00:00",
                "classEndTime": "2026-12-06 10:00:00",
                "signStatus": 0,
            }]
        client.get_today_classes = get_classes

        cas_html = '<html><body><input type="hidden" name="execution" value="e2s1"/></body></html>'
        scenarios = (
            httpx.Response(302, headers={"Location": to_webvpn_url("https://sso.buaa.edu.cn/login")}),
            httpx.Response(200, text=cas_html),
        )
        try:
            for idx, scan_resp in enumerate(scenarios):
                operations.ledger.db.execute("DELETE FROM operations")
                operations.ledger.db.commit()
                client.user_id, client.session_id = "uid-w", f"sid-w-{idx}"

                def handle(request: httpx.Request, reply=scan_resp) -> httpx.Response:
                    if "get_timestamp.action" in request.url.path:
                        ts = str(int(now_dt.replace(tzinfo=CHINA).timestamp() * 1000))
                        return httpx.Response(200, json={"timestamp": ts})
                    if "get_sign_secret.action" in request.url.path:
                        return httpx.Response(200, json={
                            "STATUS": "0",
                            "taskid": "task-w",
                            "signSecret": "0123456789abcdef0123456789abcdef",
                        })
                    return reply

                if client._client:
                    await client._client.aclose()
                client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False)
                ok, _ = await client.perform_signin("8001")
                self.assertFalse(ok)
                self.assertIsNone(client.session_id)
                record = client.signin_record("8001")
                self.assertIsNotNone(record)
                self.assertEqual(record[0], "failed")
        finally:
            await client.close()
            operations.ledger.db.close()
            operations.ledger = prev
            wall.stop()

    async def test_ibuaa_process_wide_corp_config_cache_shares_across_accounts(self):
        priv, pub_b64 = _make_corp_rsa_pair()
        server = FakeIbuaaServer(priv, pub_b64)
        c1 = IbuaaAccountClient(operation_user="stu-1", credentials_provider=lambda: ("stu-1", "pw1"))
        c2 = IbuaaAccountClient(operation_user="stu-2", credentials_provider=lambda: ("stu-2", "pw2"))
        c1._client = httpx.AsyncClient(transport=httpx.MockTransport(server.handle), trust_env=False)
        c2._client = httpx.AsyncClient(transport=httpx.MockTransport(server.handle), trust_env=False)
        try:
            await c1.acquire_iclass_oauth_code(SIGNIN_OAUTH_URL)
            await c2.acquire_iclass_oauth_code(SIGNIN_OAUTH_URL)
            conf_fetches = sum(1 for _, p, _ in server.calls if p == "/wework_admin/client_corp_conf")
            self.assertEqual(conf_fetches, 1)
        finally:
            await c1.close()
            await c2.close()

    def test_cas_parser_detect_captcha_supports_quoted_keys_and_reversed_order(self):
        variants = (
            'config.captcha = { type: "image", id: "cid-1" };',
            'config.captcha = { "type": "image", "id": "cid-2" };',
            "config.captcha = { 'id': 'cid-3', 'type': 'image' };",
        )
        expected = ("cid-1", "cid-2", "cid-3")
        for snippet, want_id in zip(variants, expected):
            with self.subTest(snippet=snippet):
                self.assertEqual(CasParser.detect_captcha(snippet), ("image", want_id))
                self.assertIsNone(CasParser.manual_verification(snippet))

    async def test_iclass_get_classes_200_cas_html_triggers_session_expired(self):
        client = IclassClient(mode="webvpn")
        client.operation_user = "fixture-html-read"
        client.user_id, client.session_id = "uid-r", "sid-r"
        cas_html = '<html><body><input type="hidden" name="execution" value="e3s1"/></body></html>'
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, text=cas_html)),
            trust_env=False,
        )
        try:
            with self.assertRaises(IclassSessionExpired):
                await client.get_classes(datetime(2026, 12, 6).date())
            self.assertIsNone(client.session_id)
            self.assertIsNone(client.user_id)
        finally:
            await client.close()

    async def test_timestamp_auth_expiry_and_10digit_seconds_normalization(self):
        prev = operations.ledger
        operations.ledger = operations.OperationLedger()
        now_dt = datetime(2026, 12, 6, 8, 59, 50)
        wall = patch("core.operations.time.time", lambda: now_dt.replace(tzinfo=CHINA).timestamp())
        wall.start()
        client = IclassClient(mode="webvpn")
        client.operation_user = "fixture-ts-user"
        client.clock = lambda: now_dt
        client.ibuaa = SimpleNamespace(
            operation_user="fixture-ts-user",
            credentials_provider=lambda: ("fixture-ts-user", "pw"),
            acquire_iclass_oauth_code=AsyncMock(return_value="oauth-ts-code"),
        )
        async def get_classes():
            return [{
                "courseSchedId": "8002",
                "classBeginTime": "2026-12-06 09:00:00",
                "classEndTime": "2026-12-06 10:00:00",
                "signStatus": 0,
            }]
        client.get_today_classes = get_classes

        cas_html = '<html><body><input type="hidden" name="execution" value="e4s1"/></body></html>'
        try:
            # 1) WebVPN 302 & 200 HTML on get_timestamp.action -> IclassSessionExpired & session cleared
            for bad_ts in (
                httpx.Response(302, headers={"Location": to_webvpn_url("https://sso.buaa.edu.cn/login")}),
                httpx.Response(200, text=cas_html),
            ):
                client.user_id, client.session_id = "uid-t", "sid-t"
                if client._client:
                    await client._client.aclose()
                client._client = httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda r, resp=bad_ts: resp),
                    trust_env=False,
                )
                with self.assertRaises(IclassSessionExpired):
                    await client.perform_signin("8002")
                self.assertIsNone(client.session_id)

            # 2) 10-digit seconds from get_timestamp.action -> normalized to 13-digit ms on stu_scan_sign
            client.user_id, client.session_id = "uid-t", "sid-t"
            sec_ts = str(int(now_dt.replace(tzinfo=CHINA).timestamp()))
            seen_scan_ts = []

            def handle_norm(request: httpx.Request) -> httpx.Response:
                if "get_timestamp.action" in request.url.path:
                    return httpx.Response(200, json={"timestamp": sec_ts})
                if "get_sign_secret.action" in request.url.path:
                    return httpx.Response(200, json={
                        "STATUS": "0",
                        "taskid": "task-ts",
                        "signSecret": "0123456789abcdef0123456789abcdef",
                    })
                seen_scan_ts.append(dict(request.url.params)["timestamp"])
                return httpx.Response(200, json={"STATUS": "0"})

            await client._client.aclose()
            client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle_norm), trust_env=False)
            ok, _ = await client.perform_signin("8002")
            self.assertTrue(ok)
            self.assertEqual(seen_scan_ts, [str(int(sec_ts) * 1000)])
        finally:
            await client.close()
            operations.ledger.db.close()
            operations.ledger = prev
            wall.stop()

    async def test_boya_refresh_clears_stale_and_paused_action_never_claims_uncertain(self):
        from server import app as backend
        acc = backend.AccountState("fixture-boya-refresh", remember=False, auto_checkin=False)
        acc.boya_client.token = "tok"
        acc.boya_health = {"stale": True, "last_success": None, "error": "old"}
        acc.boya_client.query_courses = lambda: [{"id": 1}]
        acc.boya_client.query_chosen_courses = lambda: []
        acc.boya_client.query_statistics = lambda: {"validCount": 0}
        try:
            with patch.dict(backend.accounts, {acc.username: acc}, clear=True), \
                 patch.object(backend, "ensure_boya_read_session", return_value=True), \
                 patch.object(backend.boya_scheduler, "record_external_sync") as rec_sync:
                res = await backend.refresh_boya_data(username=acc.username)
            self.assertEqual(res["status"], "success")
            self.assertFalse(acc.boya_health["stale"])
            rec_sync.assert_called_once_with(acc)

            with patch.dict(backend.accounts, {acc.username: acc}, clear=True), \
                 patch.object(backend, "perform_boya_action", side_effect=SchoolTrafficPaused("已达到本应用的请求频率上限，请等待冷却后再试", 60)):
                err_res = await backend.boya_action_response(
                    backend.BoyaActionRequest(course_id=101, username=acc.username),
                    "select",
                )
            self.assertEqual(err_res["status"], "error")
            self.assertIn("频率上限", err_res["message"])
            self.assertNotIn("待官方复核", err_res["message"])
        finally:
            await acc.client.close()
            await acc.ibuaa.close()
            acc.boya_client.close()


if __name__ == "__main__":
    unittest.main()
