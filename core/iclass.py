"""
BUAA 课程签到 (iclass) 核心服务模块
复刻自 BUAASubnet/UBAA LocalSigninApiBackend & SigninClient
"""

import base64
import asyncio
import datetime
import hashlib
import hmac
import logging
import secrets
import string
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import httpx
from contextvars import ContextVar
from core import school_traffic

from core.cas import CasParser
from core.cas_transport import resolve_auth_redirect, follow_auth_response, CasFlowError, CasCaptchaRequired, CasManualVerification, REDIRECTS
from core.domain import now as china_now, trusted_url, regular_allowed, regular_window, CHINA
from core.ibuaa import IbuaaAccountClient, IbuaaError, SIGNIN_OAUTH_URL
from core import operations
from core.regular_policy import MAX_POSTS, minimum_retry_delay
from core.webvpn import from_webvpn_url, to_webvpn_url

logger = logging.getLogger("buaa_signin")


class IclassSessionExpired(RuntimeError):
    """An explicit authentication response, distinct from a transport failure."""


class IclassReadError(RuntimeError):
    """A failed read must not discard credentials or authorize a write."""

SIGNIN_MY_CENTER_URL = "https://iclass.buaa.edu.cn:8346/?type=jumpMyCenter"
SIGNIN_SECRET_URL = "https://iclass.buaa.edu.cn:8346/app/course/get_sign_secret.action"
SIGNIN_SCAN_URL = "https://iclass.buaa.edu.cn:8346/app/course/stu_scan_sign.action"
SIGNIN_LOGIN_REDIRECT_LIMIT = 10
_NONCE_ALPHABET = string.ascii_letters + string.digits


def generate_sign_nonce(length: int = 8) -> str:
    """生成 8 位字母数字随机 nonce（用于 JYDSIGN 签名，禁止写入日志）。"""
    return "".join(secrets.choice(_NONCE_ALPHABET) for _ in range(length))


def compute_jydsign(sign_secret: str, taskid: str, nonce: str) -> str:
    """计算 JYDSIGN HMAC-SHA256 十六进制签名，对齐 BUAA stu_scan_sign 合同。"""
    payload = f"JYDSIGN{taskid}{nonce}stu_scan_sign".encode("utf-8")
    return hmac.new(sign_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def extract_login_name_from_url(url: str) -> Optional[str]:
    """从重定向 URL 或 Location 中提取 loginName 查询参数"""
    if not url:
        return None
    parsed = urllib.parse.urlsplit(url)
    query_params = urllib.parse.parse_qs(parsed.query)
    if "loginName" in query_params and query_params["loginName"]:
        return query_params["loginName"][0]
    # 尝试在整个 URL 字符串中匹配 loginName=...
    if "loginName=" in url:
        part = url.split("loginName=", 1)[1]
        raw_val = part.split("&", 1)[0].split("#", 1)[0]
        return urllib.parse.unquote(raw_val)
    return None


def resolve_redirect_url(current_url: str, location: str) -> str:
    """处理相对路径或绝对路径的重定向目标 URL"""
    return resolve_auth_redirect(current_url, location)


def sanitize_signin_message(success: bool, raw_message: Optional[str]) -> str:
    """标准化签到反馈文案，保持与 UBAA 一致的友好提示"""
    if success:
        return raw_message if (raw_message and raw_message.strip()) else "签到成功"
    msg = raw_message or ""
    if "已签到" in msg:
        return "您今天已经签到过了"
    if "未开始" in msg:
        return "当前还未到签到时间"
    if "不是上课时间" in msg:
        return "当前不是上课时间，无法签到"
    if "已结束" in msg:
        return "本次签到已结束"
    if "范围" in msg:
        return "当前不在可签到范围内"
    if "用户不存在" in msg:
        return "签到账号不存在，请联系管理员"
    if "课程" in msg and "不存在" in msg:
        return "未找到对应课程，请刷新后重试"
    return msg if msg else "签到失败，请稍后重试"


class IclassClient:
    def __init__(self, mode: str = "direct"):
        """
        mode: 'direct' (校园网直连) 或 'webvpn' (外网 WebVPN)
        """
        self.mode = mode.lower()
        self._client: Optional[httpx.AsyncClient] = None
        self._cookies = httpx.Cookies()
        self.user_info: Dict[str, Any] = {}
        self.user_id: Optional[str] = None
        self.session_id: Optional[str] = None
        self.login_name: Optional[str] = None
        self.last_error: Optional[str] = None
        self.request_guard = lambda: True
        self.operation_user = None
        self.traffic_allowed = lambda: True
        self.interactive_auth = ContextVar("iclass_interactive_auth", default=False)
        self.final_write_guard = ContextVar("iclass_final_write_guard", default=None)
        self.verification_required = lambda reason: None
        self._sms_form = None
        self.clock = china_now
        self._signin_lock = asyncio.Lock()
        self.actual_sign_posts = 0
        self.credentials_provider = None
        self.ibuaa: Optional[IbuaaAccountClient] = None
        self._owns_ibuaa = False

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"
                    ),
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                },
                cookies=self._cookies,
                verify=True,
                trust_env=False,
                timeout=httpx.Timeout(timeout=20.0, connect=4.0),
                follow_redirects=False,
                event_hooks={"request": [self._before_request], "response": [self._after_response]},
            )
        return self._client

    async def _before_request(self, request):
        # The SQLite transaction is short, but a competing process can hold its lock.
        await asyncio.to_thread(school_traffic.request_guard, self, request)
        final_guard = self.final_write_guard.get()
        if not self.traffic_allowed() or (final_guard is not None and not final_guard()):
            raise school_traffic.SchoolTrafficPaused("账号已暂停或操作窗口已结束，未发送请求")

    async def _after_response(self, response):
        await asyncio.to_thread(school_traffic.note_response, self, response)

    def wrap_url(self, url: str) -> str:
        """根据当前连接模式决定是否进行 WebVPN URL 封装"""
        if self.mode == "webvpn":
            return to_webvpn_url(url)
        return url

    def is_authenticated(self) -> bool:
        return bool((self.user_id and self.session_id) or self.user_info.get("schoolid"))

    def _get_ibuaa_client(self) -> IbuaaAccountClient:
        if self.ibuaa is None:
            self.ibuaa = IbuaaAccountClient(
                operation_user=self.operation_user,
                credentials_provider=self.credentials_provider,
                traffic_allowed=lambda: self.traffic_allowed(),
                interactive_auth_getter=lambda: self.interactive_auth.get(),
            )
            self._owns_ibuaa = True
        else:
            if self.operation_user and not self.ibuaa.operation_user:
                self.ibuaa.operation_user = self.operation_user
            if self.credentials_provider is not None and self.ibuaa.credentials_provider is None:
                self.ibuaa.credentials_provider = self.credentials_provider
        return self.ibuaa

    async def close(self):
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None
        if self._owns_ibuaa and self.ibuaa is not None:
            await self.ibuaa.close()
        self._cookies.clear()
        self.user_id = None
        self.session_id = None
        self.login_name = None
        self.user_info.clear()
        self._captcha_form = None
        self._sms_form = None

    async def get_captcha_image(self, captcha_id: str) -> Optional[str]:
        """获取验证码并返回 Base64 编码的 data URL"""
        base_url = self.wrap_url("https://sso.buaa.edu.cn/captcha")
        resp = await self.client.get(base_url, params={"captchaId":captcha_id})
        if resp.status_code == 200:
            b64 = base64.b64encode(resp.content).decode("utf-8")
            return f"data:image/jpeg;base64,{b64}"
        return None

    async def _captcha_result(self, username, response, info):
        kind, captcha_id = info
        challenge = secrets.token_urlsafe(24)
        self._captcha_form = (username, self.mode, challenge, response, time.monotonic() + 300)
        try:
            image = await self.get_captcha_image(captcha_id)
        except httpx.HTTPError:
            image = None
        return {"status":"captcha_required", "captcha_id":challenge,
                "captcha_type":kind, "captcha_image":image, "mode":self.mode,
                "message":"统一认证需要验证码，请输入图中内容后再提交" if image else "学校要求额外验证，验证码暂未加载，请重试或先在学校官方页面处理"}

    async def login_sso(self, username: str, password: str, captcha: str = "", captcha_id: str = "") -> Dict[str, Any]:
        # A failed new authentication cannot keep an old business identity live.
        self.user_info = {}
        self.user_id = self.session_id = self.login_name = None
        self._sms_form = None
        sso_url = self.wrap_url("https://sso.buaa.edu.cn/login")
        pending = getattr(self, '_captcha_form', None)
        self._captcha_form = None
        retry_challenge = bool(captcha and pending and pending[:3] == (username, self.mode, captcha_id)
                               and pending[4] > time.monotonic())
        password_started = False
        try:
            if retry_challenge:
                response = pending[3]
            else:
                response = await self.client.get(sso_url)
                if response.status_code in REDIRECTS:
                    await follow_auth_response(response, self.client, self.mode)
                    return await self._finish_sso_login(username)
                if response.status_code != 200:
                    if response.status_code == 403:
                        raise CasManualVerification("verification_required")
                    return {"status":"failed","message":"统一认证登录页面暂不可用，请稍后重试"}
                reason = CasParser.manual_verification(response.text)
                if reason:
                    raise CasManualVerification(reason)
                info = CasParser.detect_captcha(response.text)
                if info:
                    return await self._captcha_result(username, response, info)
            html = response.text
            if CasParser.is_ignorable_password_expiry(html):
                await follow_auth_response(response, self.client, self.mode)
                return await self._finish_sso_login(username)
            error = None if retry_challenge else CasParser.find_login_error(html)
            if error:
                return {"status":"failed","message":error}
            if not CasParser.extract_execution(html):
                raise CasManualVerification("verification_required")
            params = CasParser.build_login_params(html, username, password, captcha=captcha)
            password_started = True
            submitted = await self.client.post(sso_url, data=params)
            await follow_auth_response(submitted, self.client, self.mode)
            return await self._finish_sso_login(username)
        except CasCaptchaRequired as challenge:
            return await self._captcha_result(username, challenge.response, challenge.captcha)
        except CasManualVerification as error:
            return {"status": error.reason, "message": str(error), "mode": self.mode}
        except school_traffic.SchoolTrafficPaused as error:
            return {"status": "failed", "message": str(error), "retry_after": error.retry_after}
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return {"status": "failed", "message": "统一认证连接未建立，请检查网络通道",
                    "retry_other_route": not password_started and not retry_challenge}
        except httpx.HTTPError:
            return {"status": "failed", "message": "统一认证通信未完成，请核对后手动重试"}
        except CasFlowError as error:
            return {"status":"failed","message":str(error)}

    async def send_sms_code(self, username):
        """The explicit SMS sign-in option on the school's public CAS page."""
        if self._sms_form and self._sms_form[:2] == (username, self.mode) and self._sms_form[3] > time.monotonic():
            return {"status": "failed", "message": "当前验证码仍在有效期内，请先使用已收到的短信"}
        self._sms_form = None
        self._captcha_form = None
        self.user_info = {}
        self.user_id = self.session_id = self.login_name = None
        sso_url = self.wrap_url("https://sso.buaa.edu.cn/login")
        response = await self.client.get(sso_url)
        if response.status_code != 200 or not CasParser.extract_execution(response.text):
            return {"status": "failed", "message": "学校未提供可用的短信登录表单，请在官方页面处理"}
        reason = CasParser.manual_verification(response.text)
        if reason:
            return {"status": reason, "message": "当前学校验证需要在官方页面完成"}
        result = await self.client.post(
            self.wrap_url("https://sso.buaa.edu.cn/token"), json={"username": username},
        )
        if result.status_code != 200:
            return {"status": "failed", "message": "学校未确认发码，请稍后在官方页面核对"}
        payload = result.json()
        ttl = payload.get("expire_in") if isinstance(payload, dict) else None
        if isinstance(ttl, str) and ttl.isascii() and ttl.isdigit() and len(ttl) <= 6:
            ttl = int(ttl)
        if not isinstance(payload, dict) or payload.get("status") != "success" or type(ttl) is not int or ttl <= 0:
            return {"status": "failed", "message": "学校未确认发码，请稍后在官方页面核对"}
        challenge = secrets.token_urlsafe(24)
        ttl = min(ttl, 300)
        self._sms_form = (username, self.mode, challenge, time.monotonic() + ttl, response)
        output = {"status": "sms_sent", "sms_challenge": challenge, "expires_in": ttl, "mode": self.mode}
        captcha = CasParser.detect_captcha(response.text)
        if captcha:
            output["captcha_required"] = True
            output["captcha_image"] = await self.get_captcha_image(captcha[1])
        return output

    async def verify_sms_code(self, username, challenge, code, captcha=""):
        pending = self._sms_form
        if not pending or pending[:3] != (username, self.mode, challenge) or pending[3] <= time.monotonic():
            return {"status": "failed", "message": "短信验证已过期或与当前账号、通道不匹配"}
        response = pending[4]
        if CasParser.detect_captcha(response.text) and not captcha:
            return {"status": "failed", "message": "请同时输入学校图形验证码"}
        # Consume before sending. Even an ambiguous network failure must not replay.
        self._sms_form = None
        data = CasParser.build_login_params(response.text, username, code, captcha=captcha)
        data["type"] = "username_smstoken"
        try:
            submitted = await self.client.post(self.wrap_url("https://sso.buaa.edu.cn/login"), data=data)
            await follow_auth_response(submitted, self.client, self.mode)
            return await self._finish_sso_login(username)
        except CasManualVerification as error:
            return {"status": error.reason, "message": str(error)}
        except CasFlowError:
            return {"status": "failed", "message": "学校未确认短信登录，请核对验证码或在官方页面处理"}

    async def _finish_sso_login(self, username):
        activation = await self.client.get(self.wrap_url("https://uc.buaa.edu.cn/api/login?target=https%3A%2F%2Fuc.buaa.edu.cn%2F%23%2Fuser%2Flogin"))
        await follow_auth_response(activation, self.client, self.mode)
        response = await self.client.get(self.wrap_url("https://uc.buaa.edu.cn/api/uc/status"))
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(payload, dict) or str(payload.get("code")) != "0" or not isinstance(data, dict) or not (data.get("schoolid") or data.get("username")):
            self.user_info = {}
            return {"status": "failed", "message": "官方未确认登录身份"}
        if str(username).isascii() and str(username).isdigit() and str(data.get("schoolid") or data.get("username")) != str(username):
            self.user_info = {}
            return {"status": "failed", "message": "官方登录身份与请求账号不一致"}
        self.user_info = {"name": data.get("name") or data.get("realName") or username, "schoolid": data.get("schoolid") or data["username"], "department": data.get("department") or ""}
        return {"status": "success", "user": self.user_info}

    async def resolve_login_name(self) -> Optional[str]:
        """
        通过跟踪 iclass MyCenter 跳转页提取 loginName
        对应 UBAA LocalSigninApiBackend.resolveLoginName
        """
        if self.login_name:
            return self.login_name

        raw_url = SIGNIN_MY_CENTER_URL
        name = extract_login_name_from_url(raw_url)
        if name:
            self.login_name = name
            return name

        curr_url = self.wrap_url(raw_url)
        try:
            for _ in range(SIGNIN_LOGIN_REDIRECT_LIMIT):
                resp = await self.client.get(curr_url)
                final_url = str(resp.url)
                if resp.status_code == 200 and urllib.parse.urlsplit(from_webvpn_url(final_url)).hostname == "sso.buaa.edu.cn":
                    reason = CasParser.manual_verification(resp.text)
                    if reason or CasParser.detect_captcha(resp.text):
                        self.verification_required(reason or "captcha_required")
                        return None
                if self.mode == "webvpn":
                    final_url = from_webvpn_url(final_url)

                name = extract_login_name_from_url(trusted_url(final_url))
                if name:
                    self.login_name = name
                    return name

                location = resp.headers.get("Location")
                if location:
                    loc_unwrapped = from_webvpn_url(location) if self.mode == "webvpn" else location
                    loc_unwrapped = resolve_auth_redirect(final_url, loc_unwrapped, 'direct')
                    name = extract_login_name_from_url(loc_unwrapped)
                    if name:
                        self.login_name = name
                        return name

                if resp.status_code not in range(300, 400) or not location:
                    return None

                resolved = resolve_redirect_url(final_url, loc_unwrapped)
                name = extract_login_name_from_url(resolved)
                if name:
                    self.login_name = name
                    return name

                curr_url = self.wrap_url(resolved)
        except Exception as e:
            logger.warning(f"Error during resolve_login_name: {type(e).__name__}")
            self.last_error = f"连接 iclass 服务失败: {type(e).__name__}"
            return None

        return None

    async def login_iclass(self) -> bool:
        """
        使用解析出的 loginName 登录 iclass 移动客户端系统
        优先接入当前主流 8346 端口 /esp/auth/signIn，同时兼容备用 8347 端口
        """
        login_name = await self.resolve_login_name()
        if not login_name:
            verified_id = self.user_info.get("schoolid")
            if isinstance(verified_id, str) and verified_id.strip():
                login_name = verified_id.strip()
                self.login_name = login_name
        if not login_name:
            self.last_error = self.last_error or "未取得可信课堂登录名，请重新认证"
            return False

        # 方案一：8346 端口 /esp/auth/signIn (当前官方移动端/外网主流接口，响应极速)
        esp_login_url = self.wrap_url("https://iclass.buaa.edu.cn:8346/esp/auth/signIn")
        try:
            esp_resp = await self.client.get(
                esp_login_url,
                params={
                    "flag": "3",
                    "verifyCode": "",
                    "verifyUuid": "",
                    "loginName": login_name,
                    "password": "",
                    "verificationType": "",
                    "deviceType": "phone",
                },
                timeout=httpx.Timeout(timeout=5.0, connect=3.0),
            )
            if esp_resp.status_code == 200:
                data = esp_resp.json()
                meta = data.get("meta") or {}
                if meta.get("code") == "0" or meta.get("success") is True:
                    result = data.get("data", {}).get("result", {})
                    self.user_id = str(result.get("id") or "")
                    self.session_id = result.get("sessionId") if isinstance(result.get("sessionId"), str) else None
                    real_name = result.get("realName") or result.get("nickName")
                    if real_name:
                        self.user_info["name"] = real_name
                    if self.user_id and self.session_id:
                        return True
        except Exception as e:
            logger.debug(f"8346 esp/auth/signIn attempt: {type(e).__name__}")

        # 方案二：8347 端口 /app/user/login.action (旧版客户端接口降级兜底)
        app_login_url = self.wrap_url("https://iclass.buaa.edu.cn:8347/app/user/login.action")
        try:
            resp = await self.client.get(
                app_login_url,
                params={
                    "password": "",
                    "phone": login_name,
                    "userLevel": "1",
                    "verificationType": "2",
                    "verificationUrl": "",
                },
                timeout=httpx.Timeout(timeout=4.0, connect=2.5),
            )
            if resp.status_code == 200:
                data = resp.json()
                status = str(data.get("STATUS", ""))
                if status in ("0", "200", "success"):
                    result = data.get("result") or {}
                    self.user_id = str(result.get("id") or "")
                    self.session_id = result.get("sessionId") if isinstance(result.get("sessionId"), str) else None
                    real_name = result.get("realName") or result.get("nickName")
                    if real_name:
                        self.user_info["name"] = real_name
                    return bool(self.user_id and self.session_id)
                else:
                    self.last_error = data.get("ERRMSG") or "iclass 登录失败"
        except Exception as e:
            self.last_error = f"连接 iclass 接口失败: {type(e).__name__}"

        return bool(self.user_id and self.session_id)

    async def ensure_iclass_session(self) -> bool:
        """确保当前具备可用的 iclass userId 与 sessionId"""
        if self.user_id and self.session_id:
            return True
        return await self.login_iclass()

    async def get_today_classes(self) -> List[Dict[str, Any]]:
        return await self.get_classes(self.clock().date())

    async def get_classes(self, class_date) -> List[Dict[str, Any]]:
        """
        获取今日排课列表及签到状态
        对应 UBAA LocalSigninApiBackend.getTodayClasses
        """
        if not await self.ensure_iclass_session():
            # Failed bootstrap can be a routing/HTTP/protocol failure. It does
            # not establish that the existing SSO cookies need a password POST.
            raise IclassReadError("课堂会话暂未建立，请检查网络或在界面重新连接")

        date_str = class_date.strftime("%Y%m%d")

        headers = {"sessionId": self.session_id or ""}
        params = {"id": self.user_id or "", "dateStr": date_str}

        candidate_urls = [
            self.wrap_url("https://iclass.buaa.edu.cn:8346/app/course/get_stu_course_sched.action"),
            self.wrap_url("https://iclass.buaa.edu.cn:8347/app/course/get_stu_course_sched.action"),
        ]

        errors = []
        for url in candidate_urls:
            try:
                resp = await self.client.get(
                    url,
                    headers=headers,
                    params=params,
                    timeout=httpx.Timeout(timeout=4.0, connect=2.5),
                )
                expired = resp.status_code == 401
                if resp.status_code in REDIRECTS and resp.headers.get("location"):
                    target = resolve_auth_redirect(str(resp.url), resp.headers["location"], self.mode)
                    parsed = urllib.parse.urlsplit(from_webvpn_url(target))
                    expired = (parsed.hostname in ("sso.buaa.edu.cn", "uc.buaa.edu.cn", "d.buaa.edu.cn")
                               and parsed.path in ("/login", "/api/login"))
                if expired:
                    self.user_id = self.session_id = None
                    raise IclassSessionExpired("课堂会话失效，请重新认证")
                resp.raise_for_status()
                if "<html" in resp.text.lower() and CasParser.extract_execution(resp.text):
                    self.user_id = self.session_id = None
                    raise IclassSessionExpired("课堂会话失效，请重新认证")

                data = resp.json()
                if not isinstance(data, dict):
                    raise IclassReadError("课堂课表响应格式异常")
                # The course-read endpoint uses this exact envelope for a day
                # without a returned schedule (observed across both ports).
                # Do not generalize non-success statuses, contradictory result
                # rows or error messages into an empty successful read.
                if data == {"STATUS": "2"}:
                    return []
                status = str(data.get("STATUS", ""))
                if "STATUS" not in data or status not in ("0", "200", "success"):
                    message = data.get("ERRMSG")
                    if isinstance(message, str) and any(marker in message for marker in
                            ("未登录", "未登陆", "请重新登录", "会话失效", "会话已失效", "会话过期", "登录已过期")):
                        self.user_id = self.session_id = None
                        raise IclassSessionExpired("课堂会话失效，请重新认证")
                    raise IclassReadError("课堂服务未确认课表数据，保留现有会话")
                if not isinstance(data.get("result"), list):
                    raise RuntimeError("课堂课表响应不完整")

                classes = []
                for item in data.get("result") or []:
                    raw_status = item.get("signStatus")
                    valid_status = (type(raw_status) is int and raw_status in (0,1)) or (type(raw_status) is str and raw_status in ("0","1"))
                    sign_status = int(raw_status) if valid_status else None

                    c_sched_id = str(item.get("id") or item.get("courseSchedId") or "")
                    c_id = str(item.get("courseId") or c_sched_id)
                    begin_time = str(item.get("classBeginTime") or "")
                    end_time = str(item.get("classEndTime") or "")
                    if len(begin_time) in (5, 8):
                        begin_time = class_date.isoformat() + " " + begin_time
                    if len(end_time) in (5, 8):
                        end_time = class_date.isoformat() + " " + end_time
                    start_str = begin_time[11:16] if len(begin_time) >= 16 else (begin_time or "--")
                    end_str = end_time[11:16] if len(end_time) >= 16 else (end_time or "--")
                    room = str(item.get("classroomName") or item.get("classroom") or item.get("roomName") or "校内教室")
                    teacher = str(item.get("teacherName") or item.get("teacher") or "任课教师")

                    classes.append(
                        {
                            "id": c_sched_id,
                            "courseSchedId": c_sched_id,
                            "courseId": c_id,
                            "courseIdentityKnown": type(item.get("courseId")) in (str,int) and bool(str(item.get("courseId")).strip()) and str(item.get("courseId"))!='0',
                            "courseName": str(item.get("courseName") or "未知课程"),
                            "classBeginTime": begin_time,
                            "classEndTime": end_time,
                            "startTime": start_str,
                            "endTime": end_str,
                            "classroomName": room,
                            "classroom": room,
                            "teacherName": teacher,
                            "teacher": teacher,
                            "signStatus": sign_status,  # 0: 未签到, 1: 已签到
                        }
                    )
                return classes
            except (IclassSessionExpired, school_traffic.SchoolTrafficPaused):
                raise
            except Exception as e:
                errors.append(type(e).__name__)
                logger.debug("课表读取失败: %s", type(e).__name__)
                continue

        raise IclassReadError("课表读取失败，保留上次数据，请检查网络与认证")

    def signin_record(self, course_id):
        user = self.operation_user or self.user_info.get("schoolid")
        if not user:
            return None
        key = operations.ledger.key(user, "iclass-sign", course_id, self.clock().date())
        return operations.ledger.read(key)

    async def perform_signin(self, course_id, guard=None):
        """Manual and automatic callers share identity, window and actual POST budget."""
        if not str(course_id).isdigit() or int(course_id) <= 0:
            return False, "排课 ID 无效，未提交"
        async with self._signin_lock:
            if not self.request_guard() or (guard is not None and not guard()):
                return False, "账号、连接模式或守护状态已变化，未提交"
            if not await self.ensure_iclass_session():
                return False, "课堂认证未完成"
            user = self.operation_user or self.user_info.get("schoolid")
            if not user:
                return False, "未确认账号身份，未提交"
            query_day = self.clock().date()
            classes = await self.get_today_classes()
            course = next((c for c in classes if str(c.get("courseSchedId") or c.get("id")) == str(course_id)), None)
            if not course:
                return False, "不属于此账号今日排课，未提交"
            key = operations.ledger.key(user, "iclass-sign", course_id, self.clock().date())
            if str(course.get("signStatus")) == "1":
                operations.ledger.confirmed(key)
                return True, "官方已确认签到，无需重复提交"
            if not regular_allowed(course, self.clock()):
                return False, "不在开课前十分钟至下课的有效窗口、下课时间未核实或考勤状态未知，未提交"
            try:
                response = await self.client.get(self.wrap_url("https://iclass.buaa.edu.cn:8347/app/common/get_timestamp.action"))
            except school_traffic.SchoolTrafficPaused as exc:
                return False, str(exc)
            except httpx.HTTPError:
                return False, "获取学校时间失败，未提交签到"
            if response.status_code in REDIRECTS:
                loc = response.headers.get("Location", "")
                unwrapped = from_webvpn_url(loc) if loc else ""
                if "sso.buaa.edu.cn" in unwrapped or "/login" in unwrapped:
                    self.user_id = self.session_id = None
                    raise IclassSessionExpired("课堂会话失效，请重新认证")
                return False, "获取学校时间失败，未提交签到"
            if response.status_code in (401, 403):
                self.user_id = self.session_id = None
                raise IclassSessionExpired("课堂会话失效，请重新认证")
            if response.status_code != 200:
                return False, "获取学校时间失败，未提交签到"
            if "<html" in response.text.lower() and CasParser.extract_execution(response.text):
                self.user_id = self.session_id = None
                raise IclassSessionExpired("课堂会话失效，请重新认证")
            try:
                timestamp = response.json().get("timestamp")
            except Exception:
                timestamp = None
            if not timestamp or not str(timestamp).isdigit() or len(str(timestamp)) not in (10, 13):
                return False, "获取学校时间失败，未提交签到"
            raw_ts_str = str(timestamp)
            timestamp_ms = str(int(raw_ts_str) * 1000) if len(raw_ts_str) == 10 else raw_ts_str
            seconds = int(raw_ts_str) / (1000 if len(raw_ts_str) == 13 else 1)
            school_now = datetime.datetime.fromtimestamp(seconds, CHINA).replace(tzinfo=None)
            if abs((school_now-self.clock()).total_seconds()) > 30 or not regular_allowed(course, school_now):
                return False, "设备与学校时间偏差过大或学校窗口已关闭，未提交"
            if self.clock().date() != query_day or not self.request_guard() or (guard is not None and not guard()) or not regular_allowed(course, self.clock()):
                return False, "账号已暂停或已超过签到窗口，未提交"

            # 准备 i北航 OAuth2 + get_sign_secret.action 签名材料（位于账本认领前，失败绝不耗预算或标 uncertain）
            secret_data = await self._prepare_scan_secret()
            if isinstance(secret_data, tuple):
                return secret_data
            taskid = secret_data["taskid"]
            sign_secret = secret_data["sign_secret"]

            try:
                start, _ = regular_window(course, self.clock())
                claimed = operations.ledger.claim(key, limit=MAX_POSTS, retry_delay=lambda attempts: minimum_retry_delay(attempts, self.clock() < start and school_now < start))
            except operations.OperationBusy as exc:
                return False, str(exc)
            if not claimed:
                return True, "请求已被接受，等待官方状态同步，不再重发"
            def still_allowed():
                current = self.clock()
                return (current.date() == query_day and self.request_guard()
                        and (guard is None or guard()) and regular_allowed(course, current))

            # Both the operation claim and the shared network budget can wait.
            if not still_allowed():
                operations.ledger.failed_before_send(key)
                return False, "账号已暂停或已超过签到窗口，未提交"
            nonce = generate_sign_nonce()
            signature = compute_jydsign(sign_secret, taskid, nonce)
            scan_params = {
                "courseSchedId": str(course_id),
                "timestamp": timestamp_ms,
                "id": str(self.user_id),
                "taskid": taskid,
                "nonce": nonce,
                "signature": signature,
            }
            write_scope = self.final_write_guard.set(still_allowed)
            try:
                self.actual_sign_posts += 1
                response = await self.client.post(
                    self.wrap_url(SIGNIN_SCAN_URL),
                    params=scan_params,
                    headers={"sessionId": self.session_id},
                )
                if 300 <= response.status_code < 400:
                    loc = response.headers.get("Location", "")
                    unwrapped = from_webvpn_url(loc) if loc else ""
                    if "sso.buaa.edu.cn" in unwrapped or "/login" in unwrapped:
                        self.user_id = self.session_id = None
                    operations.ledger.finish(key, "failed")
                    return False, "课堂会话已过期或学校接口重定向，请重试"
                if response.status_code in (401, 403):
                    self.user_id = self.session_id = None
                    operations.ledger.finish(key, "failed")
                    return False, "课堂会话过期，请重新认证"
                if response.status_code >= 400:
                    operations.ledger.finish(key, "failed")
                    return False, f"学校签到接口返回 HTTP {response.status_code}，未确认成功"
                if "<html" in response.text.lower() and CasParser.extract_execution(response.text):
                    self.user_id = self.session_id = None
                    operations.ledger.finish(key, "failed")
                    return False, "课堂会话已过期，请重新认证"
                data = response.json()
                if not isinstance(data, dict) or "STATUS" not in data:
                    raise ValueError("签到返回缺少官方状态")
                raw_status = data.get("STATUS")
                status_text = "" if isinstance(raw_status, bool) or raw_status is None else str(raw_status).strip()
                if not status_text:
                    raise ValueError("签到返回状态格式无效")
                if status_text in ("0", "200", "success"):
                    result_obj = data.get("result")
                    if result_obj is None:
                        success = True
                    elif isinstance(result_obj, dict):
                        if "stuSignStatus" not in result_obj or result_obj["stuSignStatus"] is None:
                            success = True
                        else:
                            raw_sign_status = result_obj["stuSignStatus"]
                            if isinstance(raw_sign_status, bool):
                                raise ValueError("签到动作结果不明确，等待官方复核")
                            try:
                                sign_status_int = int(raw_sign_status)
                            except (TypeError, ValueError) as exc:
                                raise ValueError("签到动作结果不明确，等待官方复核") from exc
                            success = sign_status_int != 0
                    else:
                        raise ValueError("签到动作结果格式异常，等待官方复核")
                else:
                    success = False
                message = data.get("ERRMSG")
                operations.ledger.finish(key, "success" if success else "failed")
                if not success and message and "登录" in str(message):
                    self.user_id = self.session_id = None
                return success, sanitize_signin_message(success, message)
            except school_traffic.SchoolTrafficPaused as exc:
                operations.ledger.failed_before_send(key)
                self.actual_sign_posts -= 1
                return False, str(exc)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                operations.ledger.failed_before_send(key)
                self.actual_sign_posts -= 1
                return False, "连接尚未建立，未发送签到；将在有效窗口内退避重试"
            except BaseException:
                operations.ledger.finish(key, "uncertain")
                raise
            finally:
                self.final_write_guard.reset(write_scope)

    async def _prepare_scan_secret(self):
        """获取一次性的 OAuth2 code 并向 iClass :8346 申请 (taskid, signSecret)。

        失败时绝不触碰操作账本或标记 uncertain；401 时刷新 iClass 会话并重试一次。
        """
        ibuaa_client = self._get_ibuaa_client()
        for attempt in range(2):
            try:
                code = await ibuaa_client.acquire_iclass_oauth_code(SIGNIN_OAUTH_URL)
                secret_url = self.wrap_url(
                    f"{SIGNIN_SECRET_URL}?code={urllib.parse.quote(code, safe='')}"
                )
                resp = await self.client.post(
                    secret_url,
                    headers={"sessionId": self.session_id},
                )
            except asyncio.CancelledError:
                raise
            except school_traffic.SchoolTrafficPaused as exc:
                return False, str(exc)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                return False, "连接尚未建立，未发送签到；将在有效窗口内退避重试"
            except IbuaaError as exc:
                return False, str(exc)
            except Exception as exc:
                return False, f"获取签到签名密钥异常({type(exc).__name__})，未提交签到"

            if resp.status_code in (401, 403):
                if attempt == 0:
                    self.user_id = self.session_id = None
                    try:
                        refreshed = await self.login_iclass()
                    except Exception:
                        refreshed = False
                    if refreshed and self.session_id and self.user_id:
                        continue
                self.user_id = self.session_id = None
                raise IclassSessionExpired("iClass 业务会话已失效，请重新登录后再签到")
            if 300 <= resp.status_code < 400:
                loc = resp.headers.get("Location", "")
                unwrapped = from_webvpn_url(loc) if loc else ""
                if "sso.buaa.edu.cn" in unwrapped or "/login" in unwrapped:
                    self.user_id = self.session_id = None
                    raise IclassSessionExpired("iClass 业务会话已失效，请重新登录后再签到")
                return False, "iClass 签名密钥请求发生非预期跳转，未提交签到"
            if resp.status_code != 200:
                return False, f"无法获取 iClass 签名密钥 (HTTP {resp.status_code})，未提交签到"
            if "<html" in resp.text.lower() and CasParser.extract_execution(resp.text):
                self.user_id = self.session_id = None
                raise IclassSessionExpired("iClass 业务会话已失效，请重新登录后再签到")
            try:
                payload = resp.json()
            except Exception:
                return False, "iClass 签名密钥响应格式无效，未提交签到"
            if not isinstance(payload, dict):
                return False, "iClass 签名密钥响应格式无效，未提交签到"
            status = str(payload.get("STATUS", "")).strip()
            taskid = str(payload.get("taskid") or "").strip()
            sign_secret = str(payload.get("signSecret") or "").strip()
            if status != "0" or not taskid or not sign_secret:
                return False, "iClass 签名密钥响应缺少有效签名材料，未提交签到"
            return {"taskid": taskid, "sign_secret": sign_secret}
        return False, "无法获取 iClass 签名密钥，未提交签到"
