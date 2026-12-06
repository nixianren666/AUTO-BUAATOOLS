# AUTO-BUAATOOLS 注意力网与高危陷阱清单（Attention Network）

> **使用规则**：本文档记录本项目历史上真实踩过的逻辑坑、隐性耦合节点与安全红线。每次修改代码或审计机制时，必须按编号逐条对照检查；每解决一个新 Bug 或发现新边界，必须立刻追加或修订对应节点。

---

## 一、核心注意力节点表

### [节点 A1] `follow_redirects=False` + `raise_for_status()` + `except BaseException: uncertain` 死锁陷阱
- **问题根源**：项目为防 SSRF/跳转泄露，所有 `httpx.AsyncClient` 均关闭自动重定向（`follow_redirects=False`）。但旧代码在 `post()` 后直接调用 `response.raise_for_status()`，并在最外层 `except BaseException` 中将一切非白名单异常写入 `operations.ledger.finish(key, "uncertain")`。
- **实际后果**：
  - 学校封锁 `stu_auto_sign.action` 返回 `302 -> /jsp/error.jsp` 时，`httpx` 把 `302` 当作 `HTTPStatusError` 抛出，立刻被标为 **`uncertain`**；
  - 博雅/iClass 会话过期返回 `302 -> sso.buaa.edu.cn` 时，**不仅未触发会话清理与重连**，还永久锁死当天同课所有自动与手动重试（连删号重建都受 `operations.sqlite` 拦截）；
  - TD `TDClient.request()` 连不上 `10.212.28.38:8888`（`sock.connect` 零字节发出）或 `read_image` 异常也统一抛 `TDUncertain`，导致 `enabled=False` 强制停用且 7 分钟无法解除。
- **硬性防线**：
  1. 必须在 `raise_for_status()` 前显式处理 `300 <= status < 400`（`Location` 指向 CAS/登录页 -> 清理会话并抛 `*SessionExpired` / 返回过期；其他重定向 -> 明确失败 `failed`）；
  2. 确定性 `4xx/5xx`（如 `401/403` 清会话、`500` 标 `failed`）代表对端明确未按成功受理，绝不标 `uncertain`；
  3. **仅真正在发送请求后结果未明**（`ReadTimeout`、`WriteTimeout`、`RemoteProtocolError`、TCP `sendall` 开始后的通信异常、HTTP 200 响应格式损坏）才允许标记 `uncertain`。

### [节点 A2] i北航 Windows 同端互斥与双轨凭证隔离
- **物理事实**：i北航原生 Windows 协议（`qywx.buaa.edu.cn`）在学校服务端存在**同端互斥**：同一学号在另一台电脑登录 Windows 版 i北航后，本机的原生会话和本地保存的 `TGT` 会同时失效，但 **CAS 会话与手机端 i北航依然完全有效**。
- **注意边界**：
  1. **分级降级顺序**：先用内存原生会话发 `131` 拿 OAuth `code` -> 若被业务拒绝，用内存 `TGT` 走 `3004 -> 10 -> 2251` 续期并重试 `131` 一次 -> 若无 `TGT` 或 `3004` 被拒，仅用已保存密码执行 `5006 -> 3004 -> 10 -> 2251` 重建原生会话后重试 `131` 一次；
  2. **绝不越界污染**：原生 `5006` 返回 `-2006` 等错误码时，服务端对账号不存在和密码错误返回相同错误码，**绝不能将其映射为 CAS 密码错误或触发 `credentials_required` 清洗密码/CAS 会话**；
  3. **绝不绕路外网**：`131` 的参数 URL（`https://open.weixin.qq.com/connect/oauth2/authorize?...`）只是传给企业微信原生 RPC 的字符串参数，**禁止真实 HTTP 访问腾讯域名**。

### [节点 A3] 签名、`code`、原生票据零落盘与零日志铁律
- **高危敏感字段**：`password`、`code`（一次性 OAuth 码）、`taskid`、`signSecret`、`nonce`、`signature`、`tgt`、`ticket_key`、`session_key`、`hkey`、`HeadHex`、`sessionId`、完整回调 URL、原始上游错误正文。
- **检查要点**：
  1. 日志记录异常时只允许记录 `type(exc).__name__` 或脱敏分类文案，严禁使用 `str(exc)` 原样打印底层 `httpx` 异常（`httpx` 错误字符串可能包含完整带查询参数的 URL！）；
  2. 构造 `stu_scan_sign.action` 的 `params` 只能发往可信 `iclass.buaa.edu.cn:8346`（或合法 WebVPN 封装），绝对禁止打印到控制台/审计日志/WebSocket/微信；
  3. 账号注销（`/api/logout`）或移除（`/api/accounts` DELETE）时，必须同步清理该账号关联的 `ibuaa` 内存会话与票据，防止旧凭据跨账号残留。

### [节点 A4] 多账号共享安装下的流控、冷却与先轻后重秩序
- **真实事故复盘（v1.4.21~v1.4.22）**：
  1. 早期全安装采用固定请求预算，多学生并行启动立刻触发“请求频率上限”导致全员饿死；必须按 `configured ∪ recent_24h` 人数动态缩放（`installation_limits`）；
  2. 启动和重连时，必须**先接入轻量的 `iclass`，再同步较重的博雅**，并保证博雅/常规网络事件和冷却计时严格按学生隔离；
  3. `_login_locked`（手动登录）与 `_connect_single_account`（后台自动重连）必须保持统一的前后顺序，避免两边行为分裂导致先重连卡死常规考勤。

### [节点 A5] 读退避不得饿死有效签到窗
- **问题根源**：`AutoCheckinScheduler._check_account()` 在网络读取冷却期（`regular_background_retry_at > now`）直接 `return`，把后面遍历 `account.last_classes` 执行 `_check_course()` 也一起跳过。
- **后果**：若某个学生在开课前 15 分钟恰好发生一次课表读超时进入 90s~1800s 退避，哪怕内存中已经有当天的精确排课与开始/结束时间，到了签到窗口也会整节课完全错过。
- **正确做法**：冷却期内仅跳过 `get_today_classes()` 后台网络读取，若已有今日有效快照且 `client.is_authenticated()`，必须继续走 `_check_course()` 检查窗口并允许发起写前核验与签到。

### [节点 A6] 会话过期恢复闭环与 API 非 500 化
- **问题链**：`perform_signin()` 在遇到过期会话时抛出 `IclassSessionExpired`，但 `scheduler._check_course()` 捕获通用 `Exception` 后只推迟 90s->180s->1800s 而不尝试 `reconnect_account`；同时 `server/app.py` 的 `/api/signin` 未捕获异常，直接向前端返回 HTTP `500`，使前端只能展示模糊的“签到通信异常”。
- **修复基线**：
  - `scheduler._check_course()` 遇到 `IclassSessionExpired` 时立即调用一次 `self.reconnect_account(account)` 并清除阻挡；
  - `/api/signin` 永远捕捉已知认证/限流/异常并返回结构化 HTTP 200 JSON 反馈，彻底杜绝 500 黑盒报错。

### [节点 A7] `regular_health` / UI 展示与 `auto_checkin` 默认值一致性
- **注意点**：`/api/login` 创建临时 `AccountState` 占位时必须保持与配置/账号管理一致的 `auto_checkin` 状态，防止手动重登一次后自动打卡开关被静默置 `False`。

### [节点 A8] SSO HTTP 401 图像挑战优先判别、WebVPN 3xx/200 登录页解包与 `CorpConfig` 进程级复用
- **问题链**：
  1. 学校 SSO 在 `POST /login` 返回 HTTP `401` 时可能同步携带新 `captchaId`、`execution` 与错误容器，若在 `cas_transport._next_step()` 先于挑战解析直接抛通用 `CasFlowError`，会丢失图形验证码弹窗转接机会；
  2. WebVPN 模式下，`stu_scan_sign.action` 或 `get_sign_secret.action` 的会话过期 `3xx` 重定向会被外层包装为 `https://d.buaa.edu.cn/https/<hex>/login?...`，若不先调用 `from_webvpn_url()` 解包，无法识别 `sso.buaa.edu.cn` 会话失效；同样若 HTTP `200` 返回了 CAS HTML 登录页，直接 `.json()` 会因解析异常误记为 `uncertain`；
  3. 企业公钥 `client_corp_conf` 在多学生并发场景下属于租户级常量，应进程内跨账号复用并带事件循环作用域锁。
- **防线**：`_next_step` 对 `sso.buaa.edu.cn` HTTP 401 优先提取挑战/验证；`core/iclass.py` 写响应一律先 `from_webvpn_url()` 解包再校验 HTML 登录表单，`stu_scan_sign` 永不因登录页误标 `uncertain`；`core/ibuaa.py` 维护进程级 `CorpConfig` 缓存与 `reset_shared_corp_config_cache()` 测试隔离重置口。

### [节点 A9] 同源长尾边界防线（读表/时间戳 HTML 登录页、正则键兼容性、博雅刷新态与写前限流提示）
- **五处同源扩展防线**：
  1. `IclassClient.get_classes()` 与 `perform_signin()` 获取 `get_timestamp.action` 时同样可能遇到 WebVPN 封装的 `3xx` 跳转或 HTTP `200` CAS HTML 登录页，必须统一先解包、检 HTML `execution` 并清理会话抛 `IclassSessionExpired`，同时将 10 位秒级时间戳规范化为 13 位毫秒传入 `stu_scan_sign.action`；
  2. `CasParser.detect_captcha()` 不得写死 JS 对象字面量的属性顺序与无引号键名，必须兼容 `{ "type": "...", "id": "..." }` 与字段顺序互换，避免误判为 `verification_required`；
  3. `/api/boya/refresh` 刷新全量数据后必须清 `boya_health["stale"] = False`、写标准 ISO `boya_last_refresh_time` 并同步 `boya_scheduler.record_external_sync(curr)`；
  4. `boya_action_response` 遇 `SchoolTrafficPaused` 属写前零发包拦截，必须返回限流原文案，严禁误报为“写入结果可能待官方复核”。

---

## 二、注意力网动态演进规范（Living Document Protocol）

1. **何时更新**：
   - 修复任何跨模块机制缺陷后；
   - 学校接口（i北航 / iClass / CAS / WebVPN / Boya / TD）发生协议变化或发现新响应码时；
   - 遇到任何与预想不符的线上日志或用户反馈时。
2. **更新什么**：
   - 新增或更新编号节点（如 `[节点 A8]`），写明：**触发条件 -> 危害后果 -> 关联模块 -> 不可违背的防线**；
   - 同步更新 `COGNITIVE_FRAMEWORK.md` 的架构图或蝴蝶效应矩阵；
   - 保持文档内零真实学号、零密码、零凭据。
