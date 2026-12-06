"""i北航 (qywx.buaa.edu.cn) 原生协议客户端与受控 OAuth2 授权。

严格对照 BUAASubnet/UBAA ibuaa 模块实现：
- 仅用于获取 iClass OAuth2 一次性授权码，绝不污染或清除有效 CAS 会话；
- 支持 Windows 同端互斥自动降级：131 拒 -> TGT(3004->10->2251) 续期 -> 仅原生 5006 重建；
- 5006 拒绝绝不映射为 CAS 密码失效；
- 绝不在任何日志、异常或返回值中输出密钥、票据、授权码或 HeadHex。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import struct
import time
import urllib.parse
import uuid
import weakref
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple

import httpx
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.serialization import (
    load_der_public_key,
    load_pem_public_key,
)

from core import school_traffic

IBUAA_ORIGIN = "https://qywx.buaa.edu.cn"
IBUAA_APP_VERSION = "3.5.0.4370"
IBUAA_PLATFORM = "Windows-10-10.0.19045-SP0"
IBUAA_DEVICE_NAME = "UBAA"
IBUAA_CONFIG_URL = (
    f"{IBUAA_ORIGIN}/wework_admin/client_corp_conf"
    f"?version=2&platform=windows&app_version={IBUAA_APP_VERSION}&agency=beihang&is_pad=0"
)
SIGNIN_OAUTH_URL = (
    "https://open.weixin.qq.com/connect/oauth2/authorize"
    "?appid=ww11558f83e7dcb7cb"
    "&redirect_uri=https%3A%2F%2Ficlass.buaa.edu.cn%3A8346%2F%3Ftype%3DjumpMyCenter%23%2FMyCenter"
    "&response_type=code&scope=snsapi_base&state=STATE&agentid=1000191#wechat_redirect"
)

MAX_BYTES = 1024 * 1024
MAX_FIELDS = 256
FRAME_PLAIN = 0x1F
FRAME_ENCRYPTED = 0x2F

_SHARED_CORP_CONFIG: Optional["CorpConfig"] = None
_SHARED_CORP_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def reset_shared_corp_config_cache() -> None:
    """清空进程级企业配置缓存（供隔离测试重置合成公钥用）。"""
    global _SHARED_CORP_CONFIG
    _SHARED_CORP_CONFIG = None


class IbuaaError(RuntimeError):
    """Base redacted exception for iBUAA native protocol."""


class IbuaaRejected(IbuaaError):
    """Native server explicitly rejected command with non-zero i32 status code."""

    def __init__(self, code: int, message: str = ""):
        self.code = int(code)
        super().__init__(message or f"i北航原生服务拒绝请求 (状态码 {self.code})")


class IbuaaInvalidResponse(IbuaaError):
    """Malformed frame, protobuf, cipher envelope, or unexpected URL."""


class IbuaaReauthError(IbuaaError):
    """Native session cannot be established or re-authenticated (must not clear CAS)."""


# ---------------------------------------------------------------------------
# Minimal bounded Protobuf wire & frame codec (mirrors UBAA ibuaa/wire.rs)
# ---------------------------------------------------------------------------

def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value & 0x7F)
    return bytes(out)


def _read_varint(buf: memoryview, pos: int) -> Tuple[int, int]:
    result = 0
    for shift in range(0, 64, 7):
        if pos >= len(buf):
            raise IbuaaInvalidResponse("原生响应变长整数截断")
        byte = buf[pos]
        pos += 1
        if shift == 63 and byte > 1:
            raise IbuaaInvalidResponse("原生响应变长整数溢出")
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, pos
    raise IbuaaInvalidResponse("原生响应变长整数过长")


def pb_uint(field_num: int, value: int) -> bytes:
    return _encode_varint(field_num << 3) + _encode_varint(value)


def pb_blob(field_num: int, value: bytes | str) -> bytes:
    raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(raw)) + raw


def parse_message(data: bytes) -> Dict[int, Any]:
    if len(data) > MAX_BYTES:
        raise IbuaaInvalidResponse("原生消息超出大小限制")
    view = memoryview(data)
    pos = 0
    fields: Dict[int, Any] = {}
    count = 0
    while pos < len(view):
        count += 1
        if count > MAX_FIELDS:
            raise IbuaaInvalidResponse("原生消息字段数量超限")
        tag, pos = _read_varint(view, pos)
        number = tag >> 3
        if not (1 <= number <= (1 << 29) - 1):
            raise IbuaaInvalidResponse("原生消息字段编号非法")
        wire_type = tag & 7
        if wire_type == 0:
            val, pos = _read_varint(view, pos)
            fields[number] = ("uint", val)
        elif wire_type == 1:
            if pos + 8 > len(view):
                raise IbuaaInvalidResponse("原生定长字段截断")
            pos += 8
            fields[number] = ("fixed", b"")
        elif wire_type == 2:
            size, pos = _read_varint(view, pos)
            if pos + size > len(view):
                raise IbuaaInvalidResponse("原生字节字段截断")
            fields[number] = ("blob", bytes(view[pos : pos + size]))
            pos += size
        elif wire_type == 5:
            if pos + 4 > len(view):
                raise IbuaaInvalidResponse("原生32位字段截断")
            pos += 4
            fields[number] = ("fixed", b"")
        else:
            raise IbuaaInvalidResponse("原生消息不支持的 wire type")
    return fields


def msg_uint(fields: Dict[int, Any], field_num: int) -> Optional[int]:
    item = fields.get(field_num)
    if item is None:
        return None
    if item[0] != "uint":
        raise IbuaaInvalidResponse("原生字段类型不匹配(预期 uint)")
    return item[1]


def msg_req_uint(fields: Dict[int, Any], field_num: int) -> int:
    val = msg_uint(fields, field_num)
    if val is None:
        raise IbuaaInvalidResponse("原生响应缺少必要整数字段")
    return val


def msg_blob(fields: Dict[int, Any], field_num: int) -> Optional[bytes]:
    item = fields.get(field_num)
    if item is None:
        return None
    if item[0] != "blob":
        raise IbuaaInvalidResponse("原生字段类型不匹配(预期 blob)")
    return item[1]


def msg_req_blob(fields: Dict[int, Any], field_num: int) -> bytes:
    val = msg_blob(fields, field_num)
    if val is None:
        raise IbuaaInvalidResponse("原生响应缺少必要字节字段")
    return val


def encode_frame(marker: int, header: bytes, body: bytes) -> bytes:
    return bytes([marker]) + struct.pack(">I", len(header)) + header + body + bytes([marker])


def decode_frame(data: bytes) -> Tuple[int, bytes, bytes]:
    if not (6 <= len(data) <= MAX_BYTES):
        raise IbuaaInvalidResponse("原生帧长度非法")
    marker = data[0]
    if marker not in (FRAME_PLAIN, FRAME_ENCRYPTED) or data[-1] != marker:
        raise IbuaaInvalidResponse("原生帧定界标记非法")
    header_len = struct.unpack(">I", data[1:5])[0]
    payload = data[5:-1]
    if header_len > len(payload):
        raise IbuaaInvalidResponse("原生帧头长度越界")
    return marker, payload[:header_len], payload[header_len:]


# ---------------------------------------------------------------------------
# Crypto primitives (RSA-2048 chunked, AES-128-CBC + FNV-1a, bounded zlib)
# ---------------------------------------------------------------------------

def fnv1a(data: bytes) -> int:
    h = 2166136261
    for b in data:
        h = ((h ^ b) * 16777619) & 0xFFFFFFFF
    return h


def random_nonzero_key() -> bytes:
    return bytes(1 + secrets.randbelow(255) for _ in range(16))


def load_rsa_public_key(der_bytes: bytes) -> rsa.RSAPublicKey:
    key = None
    try:
        key = load_der_public_key(der_bytes)
    except Exception:
        b64 = base64.encodebytes(der_bytes).decode("ascii")
        pem = f"-----BEGIN RSA PUBLIC KEY-----\n{b64}-----END RSA PUBLIC KEY-----\n".encode("ascii")
        try:
            key = load_pem_public_key(pem)
        except Exception as exc:
            raise IbuaaInvalidResponse("企业RSA公钥格式无效") from exc
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size != 2048:
        raise IbuaaInvalidResponse("企业RSA公钥长度非2048位")
    return key


def rsa_encrypt_chunked(pub: rsa.RSAPublicKey, payload: bytes) -> bytes:
    max_chunk = (pub.key_size // 8) - 11  # 245 bytes for RSA-2048
    out = bytearray()
    for i in range(0, len(payload), max_chunk):
        out.extend(pub.encrypt(payload[i : i + max_chunk], asym_padding.PKCS1v15()))
    return bytes(out)


def aes_encrypt(key16: bytes, payload: bytes, iv: Optional[bytes] = None, nonce: Optional[int] = None) -> bytes:
    if len(key16) != 16:
        raise IbuaaInvalidResponse("AES密钥长度错误")
    if iv is None:
        iv = os.urandom(16)
    if nonce is None:
        nonce = secrets.randbelow(32768)
    checked = payload + struct.pack("<I", nonce & 0xFFFFFFFF)
    plain = checked + struct.pack(">I", fnv1a(checked))
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plain) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key16), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    return iv + ciphertext


def aes_decrypt(key16: bytes, envelope: bytes) -> bytes:
    if len(key16) != 16 or len(envelope) < 32 or len(envelope) % 16 != 0:
        raise IbuaaInvalidResponse("AES密文信封长度无效")
    iv, ciphertext = envelope[:16], envelope[16:]
    decryptor = Cipher(algorithms.AES(key16), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    try:
        unpadder = sym_padding.PKCS7(128).unpadder()
        clear = unpadder.update(padded) + unpadder.finalize()
    except ValueError as exc:
        raise IbuaaInvalidResponse("AES密文填充无效") from exc
    if len(clear) < 8:
        raise IbuaaInvalidResponse("AES解密明文长度不足")
    size = len(clear) - 8
    checked = clear[: size + 4]
    expected_hash = clear[size + 4 :]
    if struct.pack(">I", fnv1a(checked)) != expected_hash:
        raise IbuaaInvalidResponse("AES解密校验和失败")
    return clear[:size]


def zlib_compress(data: bytes) -> bytes:
    return zlib.compress(data)


def zlib_decompress_bounded(data: bytes) -> bytes:
    decomp = zlib.decompressobj()
    out = decomp.decompress(data, MAX_BYTES + 1)
    if len(out) > MAX_BYTES or decomp.unconsumed_tail:
        raise IbuaaInvalidResponse("原生zlib解压数据超限")
    flush = decomp.flush()
    if len(out) + len(flush) > MAX_BYTES:
        raise IbuaaInvalidResponse("原生zlib解压数据超限")
    return out + flush


# ---------------------------------------------------------------------------
# Protocol structures & client
# ---------------------------------------------------------------------------

@dataclass
class CorpConfig:
    corp_id: int
    public_key: rsa.RSAPublicKey


@dataclass
class Device:
    user_id: int
    corp_id: int
    device_id: uuid.UUID = field(default_factory=uuid.uuid4)

    def cli_info(self) -> bytes:
        return b"".join(
            [
                pb_blob(1, "6"),
                pb_uint(2, self.user_id),
                pb_blob(3, b""),
                pb_blob(4, str(self.device_id)),
                pb_uint(5, 65537),
                pb_blob(6, IBUAA_APP_VERSION),
                pb_blob(7, IBUAA_DEVICE_NAME),
                pb_blob(1008, IBUAA_PLATFORM),
                pb_blob(1011, "8388608"),
                pb_blob(1012, "0"),
            ]
        )

    def header(self, command: int, sequence: int, length: int, session_ticket: bytes) -> bytes:
        return b"".join(
            [
                pb_uint(1, 1),
                pb_uint(2, 6),
                pb_uint(3, self.user_id),
                pb_uint(4, 65537),
                pb_uint(5, command),
                pb_uint(6, sequence),
                pb_uint(7, length),
                pb_blob(8, str(self.device_id)),
                pb_blob(9, IBUAA_APP_VERSION),
                pb_uint(10, self.corp_id),
                pb_blob(11, session_ticket),
                pb_uint(15, 0),
                pb_blob(1001, "WXWorkLocal"),
                pb_blob(1002, "x64"),
                pb_blob(1004, b""),
            ]
        )


@dataclass
class IbuaaTicket:
    device: Device
    tgt: bytes
    key: bytes


@dataclass
class IbuaaSession:
    ticket: IbuaaTicket
    session_key: bytes
    hkey: bytes
    session_ticket: bytes
    sequence: int = 1

    def next_sequence(self) -> int:
        self.sequence += 1
        return self.sequence


def parse_corp_config(body: bytes) -> CorpConfig:
    try:
        cfg = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise IbuaaInvalidResponse("企业配置JSON解析失败") from exc
    if not isinstance(cfg, dict):
        raise IbuaaInvalidResponse("企业配置格式无效")
    raw_corp = cfg.get("corp_id")
    try:
        corp_id = int(raw_corp)
    except (TypeError, ValueError) as exc:
        raise IbuaaInvalidResponse("企业配置缺少有效 corp_id") from exc
    if corp_id <= 0:
        raise IbuaaInvalidResponse("企业配置 corp_id 非正数")
    cert_raw = (cfg.get("login_type") or {}).get("certificateinfo")
    if not isinstance(cert_raw, str):
        raise IbuaaInvalidResponse("企业配置缺少 certificateinfo")
    try:
        cert_json = json.loads(cert_raw)
        content = cert_json["content"]
    except Exception as exc:
        raise IbuaaInvalidResponse("企业证书内容解析失败") from exc
    if not isinstance(content, str):
        raise IbuaaInvalidResponse("企业证书缺少 content")
    encoded = None
    for part in content.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            if k == "corprsa":
                encoded = v
                break
    if not encoded:
        raise IbuaaInvalidResponse("企业证书缺少 corprsa")
    try:
        der = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise IbuaaInvalidResponse("企业公钥 Base64 解码失败") from exc
    return CorpConfig(corp_id=corp_id, public_key=load_rsa_public_key(der))


def _check_result(fields: Dict[int, Any], field_num: int) -> None:
    raw_val = msg_uint(fields, field_num) or 0
    low4 = struct.pack("<Q", raw_val & 0xFFFFFFFFFFFFFFFF)[:4]
    code = struct.unpack("<i", low4)[0]
    if code != 0:
        raise IbuaaRejected(code)


def extract_iclass_oauth_code(callback_url: str) -> str:
    parsed = urllib.parse.urlsplit(callback_url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "iclass.buaa.edu.cn"
        or parsed.port != 8346
        or parsed.username
        or parsed.password
    ):
        raise IbuaaInvalidResponse("i北航未返回有效的 iClass 授权回调")
    codes = urllib.parse.parse_qs(parsed.query).get("code") or []
    code = next((c for c in codes if c and c.strip()), "")
    if not code:
        raise IbuaaInvalidResponse("i北航授权回调缺少一次性授权码")
    return code


class IbuaaAccountClient:
    """按学生隔离的 i北航原生客户端与受控恢复会话管理器。"""

    def __init__(
        self,
        *,
        operation_user: Optional[str] = None,
        credentials_provider: Optional[Callable[[], Tuple[str, str]]] = None,
        traffic_allowed: Optional[Callable[[], bool]] = None,
        interactive_auth_getter: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.operation_user = operation_user
        self.credentials_provider = credentials_provider
        self.traffic_allowed = traffic_allowed or (lambda: True)
        self.interactive_auth_getter = interactive_auth_getter or (lambda: False)
        self._client: Optional[httpx.AsyncClient] = None
        self._config: Optional[CorpConfig] = None
        self._ticket: Optional[IbuaaTicket] = None
        self._session: Optional[IbuaaSession] = None
        self._lock = asyncio.Lock()

    @property
    def interactive_auth(self):
        class _Reader:
            def __init__(self, getter_provider):
                self._getter_provider = getter_provider

            def get(self):
                return self._getter_provider()()

        return _Reader(lambda: self.interactive_auth_getter)

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                verify=True,
                trust_env=False,
                timeout=httpx.Timeout(timeout=20.0, connect=4.0),
                follow_redirects=False,
                event_hooks={"request": [self._before_request], "response": [self._after_response]},
            )
        return self._client

    async def _before_request(self, request: httpx.Request) -> None:
        await asyncio.to_thread(school_traffic.request_guard, self, request)
        if not self.traffic_allowed():
            raise school_traffic.SchoolTrafficPaused("账号已暂停学校请求")

    async def _after_response(self, response: httpx.Response) -> None:
        await asyncio.to_thread(school_traffic.note_response, self, response)

    def clear_session(self) -> None:
        self._session = None
        self._ticket = None

    async def close(self) -> None:
        self.clear_session()
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def _send(self, request: httpx.Request) -> httpx.Response:
        expected_url = str(request.url)
        resp = await self.client.send(request)
        if str(resp.url) != expected_url or resp.status_code != 200:
            raise IbuaaInvalidResponse(f"i北航服务返回非预期响应 (HTTP {resp.status_code})")
        return resp

    async def load_config(self) -> CorpConfig:
        global _SHARED_CORP_CONFIG
        if self._config is not None:
            return self._config
        if _SHARED_CORP_CONFIG is not None:
            self._config = _SHARED_CORP_CONFIG
            return self._config
        loop = asyncio.get_running_loop()
        lock = _SHARED_CORP_LOCKS.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _SHARED_CORP_LOCKS[loop] = lock
        async with lock:
            if _SHARED_CORP_CONFIG is not None:
                self._config = _SHARED_CORP_CONFIG
                return self._config
            req = self.client.build_request("GET", IBUAA_CONFIG_URL)
            resp = await self._send(req)
            parsed = parse_corp_config(resp.content)
            _SHARED_CORP_CONFIG = parsed
            self._config = parsed
            return parsed

    def _build_rpc_request(
        self, path: str, cgi_name: str, user_id: int, header_bytes: bytes, frame_bytes: bytes
    ) -> httpx.Request:
        headers = {
            "Content-Type": "application/x-protobuf",
            "cgi_name": cgi_name,
            "HeadHex": base64.b64encode(header_bytes).decode("ascii"),
        }
        if user_id > 0:
            headers["uin"] = str(user_id)
        return self.client.build_request(
            "POST",
            f"{IBUAA_ORIGIN}{path}?inputf=pb&outputf=pb",
            content=frame_bytes,
            headers=headers,
        )

    async def _unkey(self, device: Device, command: int, cgi_name: str, body: bytes) -> bytes:
        header = device.header(command, 1, len(body), b"")
        frame = encode_frame(FRAME_PLAIN, header, body)
        req = self._build_rpc_request("/cgi-bin/unkey", cgi_name, device.user_id, header, frame)
        resp = await self._send(req)
        marker, resp_hdr, resp_body = decode_frame(resp.content)
        if marker != FRAME_PLAIN or msg_req_uint(parse_message(resp_hdr), 5) != command:
            raise IbuaaInvalidResponse("unkey 响应命令字或标记不匹配")
        reply = parse_message(resp_body)
        _check_result(parse_message(msg_req_blob(reply, 1)), 1)
        return msg_req_blob(parse_message(msg_req_blob(reply, 2)), 1)

    async def _business(
        self, session: IbuaaSession, command: int, path: str, cgi_name: str, body: bytes
    ) -> bytes:
        compressed = len(body) > 100
        payload = zlib_compress(body) if compressed else body
        encrypted_body = aes_encrypt(session.session_key, payload)
        device = session.ticket.device
        seq = session.next_sequence()
        header = (
            device.header(command, seq, len(encrypted_body), session.session_ticket)
            + pb_uint(12, 1)
            + pb_uint(13, 1 if compressed else 0)
            + pb_blob(1003, os.urandom(16))
        )
        encrypted_header = aes_encrypt(session.hkey, header)
        head_hex = aes_encrypt(session.hkey, header)
        frame = encode_frame(FRAME_ENCRYPTED, encrypted_header, encrypted_body)
        req = self._build_rpc_request(path, cgi_name, device.user_id, head_hex, frame)
        resp = await self._send(req)
        marker, resp_hdr_raw, resp_body_raw = decode_frame(resp.content)
        hdr_bytes = aes_decrypt(session.hkey, resp_hdr_raw) if marker == FRAME_ENCRYPTED else resp_hdr_raw
        hdr_fields = parse_message(hdr_bytes)
        if msg_req_uint(hdr_fields, 5) != command:
            raise IbuaaInvalidResponse("原生业务响应命令字不匹配")
        _check_result(hdr_fields, 7)
        body_bytes = (
            aes_decrypt(session.session_key, resp_body_raw)
            if marker == FRAME_ENCRYPTED
            else resp_body_raw
        )
        if (msg_uint(hdr_fields, 10) or 0) != 0:
            return zlib_decompress_bounded(body_bytes)
        return body_bytes

    async def _get_st(self, ticket: IbuaaTicket) -> bytes:
        device = ticket.device
        plain = (
            pb_blob(1, device.cli_info())
            + pb_blob(2, pb_blob(1, b"wework"))
            + pb_uint(3, int(time.time()))
        )
        body = (
            pb_uint(1, device.user_id)
            + pb_blob(2, aes_encrypt(ticket.key, plain))
            + pb_blob(3, ticket.tgt)
            + pb_uint(6, 1)
            + pb_uint(7, 1)
            + pb_uint(8, 1)
            + pb_uint(5, 0)
        )
        reply = await self._unkey(device, 3004, "get_st", body)
        return aes_decrypt(ticket.key, reply)

    async def _get_hkey(self, device: Device, session_key: bytes, st: bytes) -> bytes:
        if not st:
            raise IbuaaInvalidResponse("原生服务票据 ST 为空")
        challenge = secrets.randbelow(32768)
        dev_id = str(device.device_id)
        plain = pb_blob(1, device.cli_info()) + pb_uint(2, challenge) + pb_blob(4, dev_id)
        body = (
            pb_uint(1, device.user_id)
            + pb_blob(2, aes_encrypt(session_key, plain))
            + pb_blob(3, st)
            + pb_uint(6, 1)
            + pb_blob(9, dev_id)
            + pb_uint(10, 0)
            + pb_uint(1000, 0)
        )
        reply = await self._unkey(device, 10, "get_hkey", body)
        clear = aes_decrypt(session_key, reply)
        fields = parse_message(clear)
        if msg_req_uint(fields, 1) != challenge + 1:
            raise IbuaaInvalidResponse("原生 hkey 挑战数校验失败")
        hkey = msg_req_blob(fields, 3)
        if len(hkey) != 16:
            raise IbuaaInvalidResponse("原生 hkey 长度无效")
        return hkey

    async def _initialize_session(self, session: IbuaaSession) -> None:
        body = pb_blob(1, session.ticket.device.cli_info()) + pb_uint(2, 0) + pb_uint(3, 1)
        reply = await self._business(session, 2251, "/cgi-bin/key", "check_login_status", body)
        _check_result(parse_message(msg_req_blob(parse_message(reply), 1)), 1)

    async def _exchange(self, ticket: IbuaaTicket) -> IbuaaSession:
        st_bytes = await self._get_st(ticket)
        st_fields = parse_message(st_bytes)
        integrity_key = msg_blob(st_fields, 1003)
        if integrity_key:
            raise IbuaaInvalidResponse("i北航原生响应使用了未支持的完整性密钥")
        session_key = msg_req_blob(st_fields, 1)
        if len(session_key) != 16:
            raise IbuaaInvalidResponse("原生会话密钥长度无效")
        st_token = msg_req_blob(st_fields, 2)
        session_ticket = msg_blob(st_fields, 3) or b""
        hkey = await self._get_hkey(ticket.device, session_key, st_token)
        session = IbuaaSession(
            ticket=ticket,
            session_key=session_key,
            hkey=hkey,
            session_ticket=session_ticket,
            sequence=1,
        )
        await self._initialize_session(session)
        return session

    async def _login_with_password(self, username: str, password: str) -> IbuaaSession:
        cfg = await self.load_config()
        device = Device(user_id=0, corp_id=cfg.corp_id, device_id=uuid.uuid4())
        response_key = random_nonzero_key()
        plain = (
            pb_uint(1, device.corp_id)
            + pb_blob(2, username.strip())
            + pb_blob(3, password)
            + pb_blob(4, response_key)
            + pb_blob(6, device.cli_info())
            + pb_uint(7, int(time.time()))
        )
        body = pb_blob(1, rsa_encrypt_chunked(cfg.public_key, plain))
        encrypted = await self._unkey(device, 5006, "ad_domain_login_task", body)
        clear = aes_decrypt(response_key, encrypted)
        login = parse_message(msg_req_blob(parse_message(clear), 1))
        user_id = msg_req_uint(login, 1)
        tgt = msg_req_blob(login, 2)
        tgt_key = msg_req_blob(login, 3)
        if not tgt or user_id <= 0 or len(tgt_key) != 16:
            raise IbuaaInvalidResponse("i北航登录响应缺少有效票据")
        if self._ticket is not None and self._ticket.device.user_id != user_id:
            raise IbuaaReauthError("i北航重认证账号与当前登录账号不匹配")
        device.user_id = user_id
        ticket = IbuaaTicket(device=device, tgt=tgt, key=tgt_key)
        return await self._exchange(ticket)

    async def _authorize(self, session: IbuaaSession, auth_url: str) -> str:
        body = (
            pb_blob(1, auth_url)
            + pb_blob(2, str(uuid.uuid4()))
            + pb_uint(3, session.ticket.device.user_id)
            + pb_uint(6, 0)
            + pb_uint(7, 0)
            + pb_uint(8, 0)
        )
        reply = await self._business(session, 131, "/cgi-bin/", "check_oauth2", body)
        fields = parse_message(reply)
        _check_result(parse_message(msg_req_blob(fields, 1)), 1)
        auth_fields = parse_message(msg_req_blob(fields, 2))
        if msg_req_uint(auth_fields, 2) != 1:
            raise IbuaaInvalidResponse("i北航授权状态未通过")
        callback = msg_req_blob(auth_fields, 1).decode("utf-8", errors="strict")
        return extract_iclass_oauth_code(callback)

    async def acquire_iclass_oauth_code(self, auth_url: str = SIGNIN_OAUTH_URL) -> str:
        """获取一次性的 iClass OAuth2 code；仅重建原生会话，绝不修改 CAS 状态。"""
        async with self._lock:
            # 1) 优先复用内存原生会话
            if self._session is not None:
                try:
                    return await self._authorize(self._session, auth_url)
                except IbuaaRejected:
                    # 原生会话可能因同端互斥或超时失效，清空内存会话并尝试 TGT 续期
                    self._session = None

            # 2) 若已有 TGT 尝试 3004 -> 10 -> 2251 续期一次
            if self._ticket is not None:
                try:
                    self._session = await self._exchange(self._ticket)
                    return await self._authorize(self._session, auth_url)
                except IbuaaRejected:
                    # Windows 同端互斥导致 TGT 也一并失效；保留原 ticket 直到 5006 成功替换
                    self._session = None

            # 3) 仅当本账号持有密码凭据时执行 5006 重建原生会话
            username, password = self.credentials_provider() if self.credentials_provider else ("", "")
            if not username.strip() or not password:
                raise IbuaaReauthError("扫码签名签到需要 i北航原生会话，请重新登录后重试")
            try:
                new_session = await self._login_with_password(username, password)
            except IbuaaRejected as exc:
                raise IbuaaReauthError("i北航原生认证未通过，请重新登录后再试") from exc
            self._ticket = new_session.ticket
            self._session = new_session
            try:
                return await self._authorize(self._session, auth_url)
            except IbuaaRejected as exc:
                self._session = None
                raise IbuaaReauthError("i北航原生 OAuth2 授权被拒绝") from exc
