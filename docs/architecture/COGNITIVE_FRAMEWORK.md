# AUTO-BUAATOOLS 项目认知框架与架构网（Cognitive Framework & Architecture Map）

> **文档定位**：本文档为整个 `AUTO-BUAATOOLS` 项目的唯一全局架构心智模型与长期记忆中枢，与 [`ATTENTION_NET.md`](./ATTENTION_NET.md) 配套使用。任何 Agent 在排查问题、新增功能、修改调度/认证/限流/协议代码前，必须先核对本文档中的模块边界、锁层级、不变量与蝴蝶效应矩阵；完成重要改动或发现新机制边界后，必须同步更新本文档。

---

## 一、全局分层架构与依赖拓扑

```text
+-------------------------------------------------------------------------+
| 1. 前端交互层 (web/)                                                      |
|    - web/index.html, web/app.js, web/styles.css                         |
|    - 按学生视图切换、手动签到/选课/TD、自动开关、审计日志、玻璃材质主题    |
+------------------------------------+------------------------------------+
                                     | HTTP/JSON (/api/*)
                                     v
+-------------------------------------------------------------------------+
| 2. 服务编排层 (server/app.py)                                            |
|    - AccountState (每学生独立状态机、auth_epoch、auth_lock、               |
|      regular_background_lock、client、boya_client、last_classes、       |
|      auto_checkin、regular_health、auth_requires_input)                 |
|    - 多账号生命周期: _connect_single_account / _login_locked /          |
|      reconnect_account / add_account / delete_account / logout          |
|    - 配置与敏感凭据保险箱: vault / config persistence                   |
|    - 调度器托管: AutoCheckinScheduler, BoyaScheduler,                   |
|      TDScheduler, WeChatScheduler                                       |
+-------------------+-----------------------------------+-----------------+
                    |                                   |
        +-----------v-----------+           +-----------v-----------+
        | 3. 调度守护层          |           | 4. 领域规则与门控层    |
        | core/scheduler.py      |---------->| core/domain.py        |
        | core/boya_scheduler.py |           | core/school_traffic.py|
        | core/td_scheduler.py   |           | core/operations.py    |
        | core/wechat_scheduler  |           | core/*_policy.py      |
        +-----------+-----------+           +-----------+-----------+
                    |                                   |
                    v                                   |
+-------------------------------------------------------------------------+
| 5. 协议客户端层 (core/)                                                  |
|    - CAS + WebVPN: core/cas.py, core/cas_transport.py, core/webvpn.py   |
|    - i北航原生 (qywx): core/ibuaa.py                                     |
|    - 常规课堂 (iclass): core/iclass.py                                  |
|    - 博雅 (BYKC): core/boya_client.py, core/boya_crypto.py              |
|    - 体育 TD: core/td_client.py                                         |
|    - 微信通知: core/wechat_client.py                                    |
+-------------------------------------------------------------------------+
```

---

## 二、核心协议链路全图

### 2.1 CAS + WebVPN 会话链路（Direct / WebVPN 双路线隔离）
- **路线**：Direct 直连校园网 vs WebVPN（`d.buaa.edu.cn` 封装）。
- **认证代次（`auth_epoch`）**：每次重连、切模式、退出都会递增 `account.auth_epoch`；任何后台写操作必须持 `guard` 检查 `not acc.removed and not acc.maintenance and acc.client is client and acc.auth_epoch == epoch`，杜绝切换账号或注销后的迟到响应污染新状态。
- **可信 URL 校验**：`core/domain.py:trusted_url()` 限定仅允许 HTTPS 且域名属于 `{sso.buaa.edu.cn, uc.buaa.edu.cn, iclass.buaa.edu.cn, bykc.buaa.edu.cn, d.buaa.edu.cn, qywx.buaa.edu.cn}`，校检端口、禁止 userinfo、解包检验 WebVPN 内层 URL。

### 2.2 常规课堂 iClass 读取与 i北航原生 + `JYDSIGN` 一步签到链路
> **背景与原理（2026-11-26 ~ 2026-12-06 实证）**：
> 1. 传统端口直签接口 `https://iclass.buaa.edu.cn:8181/app/course/stu_auto_sign.action` 已被学校封锁（返回 `302 -> /jsp/error.jsp`）。
> 2. 当前学校智慧教室统一走 **i北航（企业微信私有部署 `qywx.buaa.edu.cn`）OAuth2 + `JYDSIGN` HMAC 签名扫码接口**。
> 3. **为什么无需生成或扫描相册二维码即可一步完成签到**：智慧教室大屏二维码内部仅编码了 `courseSchedId` 与服务端毫秒时间戳；我们的课表读取链路已直接持有今日每门课的 `courseSchedId`，并通过 `get_timestamp.action` 实时获取学校时间戳。只要通过 i北航原生协议取得一次性的企业微信 OAuth2 `code`，即可向 `:8346/app/course/get_sign_secret.action` 换取 `(taskid, signSecret)`，本地计算 `HMAC-SHA256` 签名后直连提交 `:8346/app/course/stu_scan_sign.action`。

**完整 4 步协议链**：
1. **课表与时间基准读取**：
   - `GET/POST https://iclass.buaa.edu.cn:8347/app/course/get_stu_course_sched.action`（或既有日课表接口）获取今日课程、时间窗口（开课前 10 分钟至本节下课）与 `signStatus`（`"0"` 未签 / `"1"` 已签）。
   - `GET https://iclass.buaa.edu.cn:8347/app/common/get_timestamp.action` 获取服务器时间戳 `timestamp`，校验与本地时钟误差 `<= 30s` 且仍在有效窗口。
2. **i北航原生认证与 OAuth2 授权（`core/ibuaa.py`）**：
   - 独立直连 `https://qywx.buaa.edu.cn`（不携带 CAS Cookie，接入 `school_traffic` 预算门控）。
   - 企业配置：`GET /wework_admin/client_corp_conf?version=2&platform=windows&app_version=3.5.0.4370&agency=beihang&is_pad=0` -> 提取 `corp_id` 与 RSA-2048 公钥（`corprsa`）。
   - 登录取 TGT（命令 `5006` `ad_domain_login_task` -> `/cgi-bin/unkey?inputf=pb&outputf=pb`）：明文帧 `0x1F`，RSA-2048 PKCS#1 v1.5 分块（`<=245B`）加密账号、密码、16B 非零响应密钥与 `CliInfo`，解密响应得 `(user_id, tgt, ticket_key)`。
   - 票据交换会话（`3004 get_st` -> `10 get_hkey` -> `2251 check_login_status`）：校验 `challenge + 1`、`st_reply[1003]` 为空；后续加密帧 `0x2F` 用 `hkey` 加密头部、`session_key` 加密正文（`>100B` 启用 zlib，AES-128-CBC + PKCS#7 + LE32 nonce + BE32 FNV-1a 校验尾）。
   - 授权拿码（命令 `131` `check_oauth2` -> `/cgi-bin/?inputf=pb&outputf=pb`）：本地将授权 URL `https://open.weixin.qq.com/connect/oauth2/authorize?appid=ww11558f83e7dcb7cb&redirect_uri=https%3A%2F%2Ficlass.buaa.edu.cn%3A8346%2F%3Ftype%3DjumpMyCenter%23%2FMyCenter&...` 传入 `131`，**绝不请求腾讯服务器**；从原生响应回调 URL 提取一次性 `code`（校验 host=`iclass.buaa.edu.cn`, port=`8346`）。
3. **申请一次性签名密钥（`:8346`）**：
   - `POST https://iclass.buaa.edu.cn:8346/app/course/get_sign_secret.action?code=<CODE>`（或 WebVPN 包装），Header `sessionId: <iclass_session_id>`，空正文。
   - 返回 JSON：`{"STATUS": "0", "taskid": "...", "signSecret": "...", "expire": 60}`。
   - 若返回 HTTP `401`：调用 `login_iclass()` 刷新 iClass 会话、再拿新 `code` 重试一次（此步骤在 `operations.ledger.claim()` 之前执行，失败不消耗签到次数且不进入 `uncertain`）。
4. **计算 `JYDSIGN` 并提交签到（`:8346`）**：
   - 生成 8 位随机 ASCII 字母数字 `nonce`。
   - `signature = HMAC-SHA256(key=signSecret, msg="JYDSIGN" + taskid + nonce + "stu_scan_sign").hexdigest()`。
   - 走 `operations.ledger.claim()` 与 `final_write_guard` 门控后发送：
     `POST https://iclass.buaa.edu.cn:8346/app/course/stu_scan_sign.action`
     Query Params：`courseSchedId`, `timestamp`, `id` (`user_id`), `taskid`, `nonce`, `signature`；Header：`sessionId`；空正文。
   - 判定逻辑：`HTTP 200` 且 `STATUS in ("0", 0, "200", 200, "success")` 且（`result` 缺省/`null` 或 `result.stuSignStatus` 缺省或 `!= 0`）即确认官方接受；否则按明确失败（`failed`）或会话过期处理。

### 2.3 博雅（BYKC）与体育 TD 链路
- **博雅（BYKC）**：加密接口 + 4 类业务策略门控（`core/boya_policy.py`：仅线上自主签到/签退、系列规则黑名单如“耕趣农场”、退课意图持久化、目标类别配额），`operations.sqlite` 选课 60 秒间隔 + 分组防重，读课池统一由 `BoyaScheduler` 协调（登录时先轻后重：`iclass` 先于博雅）。
- **体育 TD**：`AutoTD 0.1.15` TCP 协议（`10.212.28.38:8888`），`kind=80` 刷卡 + `kind=100` 传图；双阶段配对（`entry` 3–4 分钟后 `exit`）、许可码按学号独立授权。*（2026-12-06 核对 upstream `AutoBoya` / `AutoTD` 仓库无新协议变更）*。

---

## 三、全局关键不变量（Invariants）与锁层级

### 3.1 不可打破的 6 条不变量
1. **单账号绝对隔离（Account Isolation）**：
   - 限流窗口、冷却计时（`school_cooldown`）、认证暂停（`school_auth_pause`）、CAS Cookie Jar、iClass 会话、i北航 `ticket/session`、操作账本（`operations`）、微信接收/发送健康状态均按 `owner`（学号）彻底隔离。
   - 安装级全局限流 `installation_limits()` 按 `configured ∪ recent_24h` 的活跃人数比例缩放，严禁因 1 个账号触发限流连坐封锁全软件其他学生。
2. **`uncertain` 状态严苛边界（Strict Uncertainty Boundary）**：
   - **仅当请求已真正发向网络且结果未知**（如 `ReadTimeout`、`WriteTimeout`、`RemoteProtocolError`、TCP `sendall` 已发出字节后断连、HTTP 200 响应体损坏无法判断成败）才允许写入 `uncertain` 冻结防重发。
   - 写前失败（限流暂停、预检未过、`ConnectError` / `ConnectTimeout` / `PoolTimeout`、`TDPreSendError`）必须回退计数或置 `failed`，**绝不消耗发包配额，绝不标记 `uncertain`**。
   - 确定性 HTTP 错误响应（`3xx` 重定向、`401/403`、`5xx`）代表服务器已明确给出非成功应答，必须分类为会话过期或 `failed`，**绝不能标 `uncertain` 永久锁死人工与自动重试**。
3. **i北航与 CAS 双轨隔离（Dual-Track Auth Isolation）**：
   - i北航 Windows 原生会话受官方**同端互斥**限制（另一台 Windows i北航上线会踢掉本机原生会话及 TGT，但不影响 CAS 与手机端）。
   - 原生 `131`/`3004` 被拒时，仅在 i北航内部降级重建（`131 -> 3004续期 -> 5006重建`），**严禁清理有效 CAS 会话**；`5006` 返回 `-2006` 等拒绝码**严禁误判为 CAS 密码错误**。
4. **先轻后重 & 读退避不饿死写窗口**：
   - 重连与登录时先接入轻量 `iclass` 再同步较重的博雅。
   - `regular_background_retry_at` 退避仅跳过后台网络读取；只要 `account.last_classes` 缓存已有今日排课，调度器仍须进入 `_check_course()` 检查已开启窗口的签到机会（`perform_signin()` 自身具备写前新鲜核验与门控）。
5. **校历作用域刚性**：所有学期进度、历史退课、已达标判断均以官方 `semesterStartDate` ~ `semesterEndDate` 为硬边界。
6. **零敏感信息泄露**：密码、PIN/密钥、`tgt`、`ticket_key`、`session_key`、`hkey`、`HeadHex`、`code`、`taskid`、`signSecret`、`nonce`、`signature`、`Cookie` 严禁写入日志、异常文案、HTTP 报错或仓库源码/测试截图。

### 3.2 锁层级（Lock Ordering，避免交叉嵌套死锁）
- `account.auth_lock`（重连/登录串行化）
- `account.regular_background_lock`（同一学生常规课表后台刷新互斥）
- `IclassClient._signin_lock`（同一学生 `perform_signin` 串行化）
- `operations.ledger.lock`（短事务 SQLite RLock，内部**绝不**调用网络 IO 或等待任何 `asyncio.Lock`）
- `school_traffic` SQLite 事务（短事务，经 `asyncio.to_thread` 调用，避免长时间阻塞事件循环）

---

## 四、跨模块修改蝴蝶效应自检矩阵（修改前必查）

| 修改目标 | 必须同步核查的上下游模块 | 常见连锁反应 |
| --- | --- | --- |
| `core/iclass.py`（认证/签到流程） | `core/ibuaa.py`, `core/domain.py`, `core/operations.py`, `core/scheduler.py`, `server/app.py (/api/signin, /api/login, _connect_single_account)`, `core/smoke.py`, `tests/test_v127_safety.py` | 写前失败误计次或误标 `uncertain`；会话过期未联动 `reconnect_account`；异常未捕获导致 `/api/signin` 500 |
| `core/ibuaa.py`（原生协议/重认证） | `core/iclass.py`, `core/domain.py`, `core/school_traffic.py`, `server/app.py`（账号绑定/退出/删号清理） | 原生 `5006` 失败误触发 CAS `credentials_required`；未接入 `school_traffic` 导致漏计流控；注销后未清内存 `ticket` |
| `core/school_traffic.py`（限流/冷却） | 全部 HTTP 客户端 (`cas_transport`, `iclass`, `ibuaa`, `boya_client`) + `server/app.py` + `operations.py` | 个人冷却连坐他人；启动/重启后历史请求计数误封当前正常请求；未计入多账号缩放系数 |
| `core/operations.py`（防重账本） | `iclass.py`, `boya_client.py`, `scheduler.py`, `boya_scheduler.py`, `td_scheduler.py` | 账本一旦误标 `uncertain`，同日同课自动和手动通道全部永久锁死 |
| `core/boya_client.py` / `td_client.py` | `boya_scheduler.py`, `td_scheduler.py`, `server/app.py` | `3xx` / TCP `connect` 失败误抛通用异常导致写操作锁死或禁用开关 |
| `core/scheduler.py` | `server/app.py`（`reconnect_account`, `regular_health`, 日志推送, `wechat_scheduler`） | `IclassSessionExpired` 未恢复会话；静默退避跳过缓存课表检查导致漏签 |
| `server/app.py`（API / `AccountState`） | `web/app.js`, `tests/test_v127_api.py`, `tests/test_network_session_separation.py` | 接口抛未捕获 500 使前端报通用错误；`auto_checkin` 默认值漂移 |
