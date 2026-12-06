# AUTO-BUAATOOLS 100 维全方位工程排查报告（2026-12-06）

> **审查范围**：全库核心协议、调度器、领域门控、防重账本、多账号并发、FastAPI 服务编排、前端/移动端交互、隐私零泄露、构建与运维。
> **状态图例**：`[通过]` 既有实现严格满足不变量；`[已修复并通过]` 本轮深度审计发现真实缺陷，已完成源码修复并通过合成回归测试；`[外部边界保留]` 属上游物理限制或尚未授权实网写入的操作边界（已在代码及文档如实声明，不作虚假保证）。

---

## 领域一：CAS / WebVPN 统一身份认证与会话隔离（D01–D10）

| 编号 | 检查维度 | 状态 | 关键依据与代码锚点 |
| --- | --- | --- | --- |
| D01 | HTTP SSO 自动升级为 HTTPS（防明文凭据外泄） | `[通过]` | `core/cas_transport.py:secure_cas_transport_url` 仅升级 `sso.buaa.edu.cn`，保留嵌套 CAS `service` 编码 |
| D02 | 可信认证域名与端口白名单 | `[通过]` | `core/domain.py:trusted_url` 仅放行 6 个官方主机与合法端口并拒绝 userinfo |
| D03 | WebVPN 内层嵌套 URL 解包校验 | `[通过]` | `core/webvpn.py` AES-128-CFB 加解密与 `trusted_url` 递归内层主机检查 |
| D04 | 重定向跟跳与凭据防重放 | `[通过]` | `core/cas_transport.py:follow_auth_response` 限定最多 10 跳，不把凭据 POST 重放到跳转目标 |
| D05 | HTTP 401 返回内嵌图形验证码优先识别 | `[已修复并通过]` | 本轮发现并修复 `core/cas_transport.py:_next_step()`：对 `sso.buaa.edu.cn` HTTP 401 先检测手动安全验证/图形验证码再报错 |
| D06 | 条件式 MFA / 短信验证本人暂停门控 | `[通过]` | `CasManualVerification` 触发 `require_verification`，持久写入 `school_auth_pause` 停止后台登录 |
| D07 | `auth_epoch` 代次隔离防迟到响应串号 | `[通过]` | `server/app.py` 每次连接/退出递增 `auth_epoch`，后台读写持 `guard` 核验代次 |
| D08 | Direct / WebVPN 双路线自动切换与 Cookie 隔离 | `[通过]` | `IclassClient` / `BoyaClient` 按模式独立初始化与清理传输会话 |
| D09 | UC root 404 兼容与后续真实身份/业务复核 | `[通过]` | `cas_transport.py:69` 放行 UC 根 404 落地页，同时强制由业务接口核实 `user_info` |
| D10 | 密码过期提示页 `ignoreAndContinue` 单次继续护栏 | `[通过]` | `cas_transport.py:81-86` 通过 `state['continued']` 防止死循环提交 |

## 领域二：i北航原生协议（`qywx.buaa.edu.cn`）与同端互斥（D11–D20）

| 编号 | 检查维度 | 状态 | 关键依据与代码锚点 |
| --- | --- | --- | --- |
| D11 | 企业配置获取与 RSA-2048 公钥严格校验 | `[通过]` | `core/ibuaa.py:parse_corp_config` 校验 `corp_id > 0`、`corprsa`、SPKI/PKCS#1 2048 位密钥 |
| D12 | 多账号进程级复用 `CorpConfig` 降频减压 | `[已修复并通过]` | 本轮将 `core/ibuaa.py:load_config` 升级为带事件循环锁的进程级共享缓存 |
| D13 | Protobuf 精简线编码与 Frame 边界（1 MiB / 256 字段） | `[通过]` | `core/ibuaa.py:parse_message / decode_frame` 防畸形 varint 与 OOM |
| D14 | RSA-2048 PKCS#1 v1.5 按 245 字节分块加密 | `[通过]` | `core/ibuaa.py:rsa_encrypt_chunked` |
| D15 | AES-128-CBC + PKCS#7 + LE32 nonce + BE32 FNV-1a 校验 | `[通过]` | `core/ibuaa.py:aes_encrypt / aes_decrypt` 双向往返校验，篡改即抛 `IbuaaInvalidResponse` |
| D16 | 有界 zlib 压缩（>100B 启用，解压上限 1 MiB） | `[通过]` | `core/ibuaa.py:zlib_compress / zlib_decompress_bounded` |
| D17 | `5006 -> 3004 -> 10 -> 2251 -> 131` 全链严格校对挑战数与完整密钥 | `[通过]` | 校验 `challenge + 1`、拒绝 `st[1003]` 非空、`131` 状态 `1` 与回调主机端口 `:8346` |
| D18 | Windows 同端互斥三级恢复不触碰有效 CAS 会话 | `[通过]` | `131` 拒 -> `3004` 续期 -> `5006` 仅原生重建；CAS Cookie 与认证代次丝毫不动 |
| D19 | `5006` 错误码 `-2006` 绝不误判为 CAS 密码错误 | `[通过]` | `5006` 被拒映射为 `IbuaaReauthError`，不触发 `credentials_required` |
| D20 | 腾讯 `open.weixin.qq.com` 零真实外网请求 | `[通过]` | 仅将授权 URL 传给 `qywx.buaa.edu.cn` 命令 `131`，隔离测试外网连接数 `0` |

## 领域三：常规课堂 `JYDSIGN` 一步签到、窗口与账本（D21–D30）

| 编号 | 检查维度 | 状态 | 关键依据与代码锚点 |
| --- | --- | --- | --- |
| D21 | 已废止 `stu_auto_sign.action (:8181)` 全面切换 `:8346` | `[通过]` | `core/iclass.py:SIGNIN_SECRET_URL / SIGNIN_SCAN_URL` 全路径迁移完成 |
| D22 | 签名密钥申请位于 `operations.ledger.claim` 之前 | `[通过]` | `_prepare_scan_secret()` 失败不扣 6 次写预算、不写 `uncertain` |
| D23 | `get_sign_secret.action` HTTP 401 刷新 `login_iclass()` 重试一次 | `[通过]` | `core/iclass.py:770-780` 单次安全刷新后重试，二次 401 抛 `IclassSessionExpired` |
| D24 | `JYDSIGN` HMAC-SHA256 签名算法与 8 位随机 nonce | `[通过]` | `compute_jydsign` 对齐 `"JYDSIGN" + taskid + nonce + "stu_scan_sign"` |
| D25 | 签到时间窗双重校验（本地时钟 + 学校服务器时间戳 <=30s） | `[通过]` | `core/iclass.py:591-600` 校验 `get_timestamp.action` 与 `regular_allowed()` |
| D26 | WebVPN `3xx` 登录重定向与 HTTP `200` CAS HTML 登录页识别 | `[已修复并通过]` | 本轮在 `core/iclass.py` 补全 `from_webvpn_url()` 解包与 `CasParser.extract_execution` 检查，防误标 `uncertain` |
| D27 | 确定性 `401/403/5xx` 记 `failed` 而非 `uncertain` | `[通过]` | 仅 `ReadTimeout/WriteTimeout/RemoteProtocolError` 或损坏 200 JSON 进入 `uncertain` |
| D28 | `stu_scan_sign.action` 响应合法成功形态兼容 | `[通过]` | 支持 `result` 缺失/`null` 与 `result.stuSignStatus != 0`，精确拒 `stuSignStatus == 0` |
| D29 | 手动与自动共享单日单课 6 次（2 组×3 次）防重预算与组间冷却 | `[通过]` | `core/operations.py` + `core/regular_policy.py` SQLite 持久防重 |
| D30 | `oauth code` / `taskid` / `signSecret` / `signature` 零日志泄露 | `[通过]` | 异常日志仅输出类名，合成 SPY 断言 0 敏感串写入 |

## 领域四：常规课堂后台调度器与恢复闭环（D31–D40）

| 编号 | 检查维度 | 状态 | 关键依据与代码锚点 |
| --- | --- | --- | --- |
| D31 | 30 分钟快照保鲜与多学生并发信号量控制 | `[通过]` | `core/scheduler.py:18,42` `Semaphore(4)` + `regular_snapshot_fresh` |
| D32 | 后台读冷却期间不饿死缓存今日课表的签到窗口 | `[已修复并通过]` | `scheduler.py:114-121` 跳过网络刷新但仍进入 `_check_course()` 检查已入窗课程 |
| D33 | `_check_course` 遇 `IclassSessionExpired` 自动触发 `reconnect_account` | `[通过]` | `scheduler.py:239-245` 恢复会话并在窗口内重试 |
| D34 | 课前 5 分钟内随机延迟首签，失败后下课前限次补签 | `[通过]` | `scheduler.py:228-235` + `BURST_POSTS` |
| D35 | 课表不确定/空结果/异常文本保守处理（`STATUS=2` 不授权签到） | `[通过]` | `test_network_session_separation.py` 合同验证 |
| D36 | 分学生分学期整门课永久暂停自动签到 | `[通过]` | `core/regular_course_policy.py` 隔离 `username + subject_id` |
| D37 | 写后立即拉取最新课表并去重态势通知（不降频） | `[通过]` | `server/app.py:note_regular_refresh` 与 `perform_signin` 后即时刷新 |
| D38 | `uncertain` 状态下仅静默对账课表、严禁重复 POST | `[通过]` | `scheduler.py:217-220` 与 `pending_notified` 去重 |
| D39 | 下线/删除账号时即时销毁调度缓存状态 | `[通过]` | `scheduler.remove_account()` 清理全部内存集合与映射 |
| D40 | 真实学校智慧教室当前无课写入边界声明 | `[外部边界保留]` | 无实时未签排课窗口时不在生产环境构造假写入测试 |

## 领域五：博雅（BYKC）课池、策略门控、选/退课与打卡（D41–D50）

| 编号 | 检查维度 | 状态 | 关键依据与代码锚点 |
| --- | --- | --- | --- |
| D41 | `3xx` 重定向与 `401` 精确触发 `BoyaSessionExpired` 不锁 `uncertain` | `[通过]` | `core/boya_client.py:278-283` 清理 token 且记 `failed` |
| D42 | HTTP `403` / `503` / 通用网关 HTML 保留原 token 不误踢 | `[通过]` | `test_network_session_separation.py:385` 验证通过 |
| D43 | 写后 `HTTP 500/503` 及 `ReadTimeout` 严密锁定 `uncertain` 防超选/重复占位 | `[通过]` | `core/boya_client.py:315-321` 与 `operation_groups` 同课锁 |
| D44 | 连接前超时 `ConnectTimeout` 回退 `failed_before_send` 不耗选课配额 | `[通过]` | `core/boya_client.py:302-307` 同步回滚 `selection-budget` |
| D45 | 仅限线上自主签到/签退候选，线下考勤绝不自动抢选 | `[通过]` | `core/domain.py:autonomous` + `boya_scheduler.py` |
| D46 | “耕趣农场”等全系列永久禁止自动选课（双关核验） | `[通过]` | 候选过滤 + 发包前二次核对，手动选课仍保留明确选择权 |
| D47 | 主动退课意图持久化（禁止自动选回已退课程） | `[通过]` | `operations.sqlite` 持久记录与外部退课快照校验 |
| D48 | 类别达标（`target_filled`）静音处理与未知校历暂停选课 | `[通过]` | 未知学期/校历直接停止自动选课，不跨学期统计历史已选 |
| D49 | 60 秒选课最小间隔 + 10 分钟心跳态势 + 独立学生锁 | `[通过]` | `boya_client.py:263` + `boya_scheduler.py` |
| D50 | 4 类筛选组合不跨页污染、搜索本地留存、签到/签退不虚构考核通过 | `[通过]` | `scripts/boya_filter_acceptance.cjs` 全量验证通过 |

## 领域六：体育 TD TCP 协议、双阶段配对、图库与许可门控（D51–D60）

| 编号 | 检查维度 | 状态 | 关键依据与代码锚点 |
| --- | --- | --- | --- |
| D51 | TCP `sock.connect` / 写前 `guard()` 失败抛出 `TDPreSendError` 不锁 7 分钟 | `[通过]` | `core/td_client.py` + `core/td_scheduler.py` 恢复状态并保留 `enabled` |
| D52 | `check()` 已发包后 `photo()` 异常严格置 `uncertain` 防重放 | `[通过]` | `check_sent` 状态机边界经 `test_td.py` 验证通过 |
| D53 | 否定或模糊回复（含嵌入“成功”的否定句）严格归 `TDRejected`/`TDUncertain` | `[通过]` | `NEGATIVE_REPLY` + `SUCCESS_REPLY` 正则严格校验 |
| D54 | 单日 3 轮上限（手动与自动共享）及进出门 180–240s / 420s 超时闭环 | `[通过]` | `core/td_scheduler.py:350,415` |
| D55 | 当日队列 `batch` 连续完成、重启恢复 `due` 且不重复发包 | `[通过]` | `sending_*` 重启保护 + SQLite 事务落盘 |
| D56 | 图库路径遍历防护、元数据剥离与单分组进出门角色锁 | `[通过]` | `core/td_store.py` 校验图像并去 EXIF，删除正忙/被引用图库防误删 |
| D57 | 无写入副作用的次数统计边界（绝不用打卡冒充查次数） | `[通过]` | 未知展示为空/待核对，不复用打卡报文骗取计数 |
| D58 | 学号逐个绑定激活、仅过期前 24h/过期续期及防未激活绕过 | `[通过]` | `core/td_license.py` + `td_gate_acceptance.cjs` |
| D59 | 校历边界与未确认周末/停开日严格封闭保护 | `[通过]` | `core/td_policy.py` 与 2026 秋官方日历边界保留 |
| D60 | 远程遥测零上传与维护者签发器私钥绝对隔离边界 | `[通过]` | 无上游遥测；`privacy_scan` 禁扫清单阻断任何 `td_issuer` 资产 |

## 领域七：多账号流控、冷却、并发锁与重启持久化（D61–D70）

| 编号 | 检查维度 | 状态 | 关键依据与代码锚点 |
| --- | --- | --- | --- |
| D61 | 单账号 `60s/3600s/86400s`（36/120/600）限流彻底按学生隔离 | `[通过]` | `core/school_traffic.py` + `operations.py` 按 `owner_key` 分片 |
| D62 | 安装级限流按 `configured ∪ recent_24h` 活跃数动态缩放防连坐 | `[通过]` | `school_traffic.py:installation_limits`（<=3 账号保底，>3 等比例扩容上限 20 倍） |
| D63 | 后台重连前置 `ensure_headroom(12)` + `login(1)` 预检避免半途卡死 | `[通过]` | `server/app.py:678-680` |
| D64 | `429 Retry-After` 数字与 HTTP 日期解析及最短 300s 个人冷却 | `[通过]` | `school_traffic.py:note_response` |
| D65 | 连接/重连统一采用“先轻量 `iclass`、后较重 `boya`”序列 | `[通过]` | `server/app.py` `_connect_single_account` 与 `_login_locked` 双路径对齐 |
| D66 | `iclass_ok=False` 触发 `regular_read_failed` 防次秒重复登录风暴 | `[通过]` | `server/app.py` 失败即入退避并记录健康态 |
| D67 | SQLite 短事务并发锁与事件循环非阻塞（`asyncio.to_thread`） | `[通过]` | `school_traffic` / `operations` 内部锁不等待任何网络或协程锁 |
| D68 | 短信登录完成与新账号占位 `auto_checkin` 开关状态一致 | `[通过]` | `server/app.py:1066` 补全 SMS 完成后属性同步 |
| D69 | 180 天账本自动剪枝保留未完成 `uncertain` 永久防重 | `[通过]` | `operations.py:prune()` 不清理 `uncertain` |
| D70 | 多学生并行登出/删除/切号不串包、无状态残留 | `[通过]` | `dispose_account` 同步关闭 `client`、`boya_client`、`ibuaa` 并加 `auth_epoch` |

## 领域八：微信助手绑定、发送退避、课前提醒与隔离（D71–D80）

| 编号 | 检查维度 | 状态 | 关键依据与代码锚点 |
| --- | --- | --- | --- |
| D71 | 官方微信协议独立实现与接收/发送通道健康状态严格分离 | `[通过]` | 发送 `-2`/超时不再被长轮询接收成功掩盖 |
| D72 | 按事件真实归属 `username` 后台路由（切前台/关窗口不影响他人） | `[通过]` | `core/wechat.py` + `wechat_acceptance.cjs` 多项验证 |
| D73 | 发送失败自动指数退避并加密留存提醒投递结果 | `[通过]` | `core/wechat.py` + `test_wechat_delivery_audit.py` |
| D74 | `target_filled` 等正常状态静音，避免无意义告警轰炸 | `[通过]` | `core/boya_scheduler.py` 仅记 info 日志不发微信 |
| D75 | 独立可选的常规课堂 15 分钟内课前提醒构造与去重 | `[通过]` | `core/course_reminders.py` SHA-256 课程时间指纹防重 |
| D76 | 解绑/删号失败时（如只读盘）内存立即停发并告警 | `[通过]` | `server/app.py:341-344` |
| D77 | 多学生切换时迟到微信状态回调不覆盖当前学生界面 | `[通过]` | `server/static/js/wechat.js` + `wechat_acceptance.cjs` |
| D78 | 配对数字验证码由本人按轮输入，不持久化原文 | `[通过]` | `wechat_acceptance.cjs` |
| D79 | 侧栏三步绿勾引导与清晰操作指示文案匹配 | `[通过]` | `wechat_acceptance.cjs` |
| D80 | 微信真实多日定时实收边界声明 | `[外部边界保留]` | 受外部腾讯上下文寿命限制，不冒称无限期免活跃自动推送 |

## 领域九：FastAPI 编排、远程管理、CSRF 与前端/移动端 UI（D81–D90）

| 编号 | 检查维度 | 状态 | 关键依据与代码锚点 |
| --- | --- | --- | --- |
| D81 | `/api/signin` 异常统一返回结构化 JSON（零 HTTP 500 崩溃） | `[通过]` | `server/app.py:1200-1215` 区分会话过期、限流与异常类名 |
| D82 | 远程无头模式首次管理密码引导、恢复码校验与 Cookie 刷新 | `[通过]` | `server/management.py` + `core/management_store.py` |
| D83 | 敏感管理写接口校验 CSRF 与账号所有权 | `[通过]` | `server/td_routes.py` + `management.py` |
| D84 | `/api/login` 校验失败错误正文脱敏（不回显提交密码） | `[通过]` | `server/app.py:954-957` `redact_login_validation` |
| D85 | 真实密码存储使用操作系统保险箱 / 本地加密，退出清除 | `[通过]` | `core/vault.py` + `dispose_account` 清理 `password` 与 `ibuaa` |
| D86 | 前端按学生筛选、视图刷新不触发写操作与非本人切换竞态 | `[通过]` | `server/static/js/app.js` + `ui_acceptance.cjs` 90+ 浏览器合同 |
| D87 | 无头服务触控手机端自适应排布与桌面/平板零几何漂移 | `[通过]` | `remote-phone.css` / `remote-phone.js` + `remote_phone_acceptance.cjs` |
| D88 | 启动动画时间线、最小化/隐藏窗口装饰渲染降载与恢复 | `[通过]` | `startup.js` / `render-lifecycle.js` / `stitch-ambient.js` |
| D89 | Uvicorn `server.td_routes` / `server.app` 启停与清理不挂死 | `[通过]` | 全量 `test_isolated.py` 多轮测试启停验证 |
| D90 | 单例运行与托盘恢复隔离（防多开冲突） | `[通过]` | `run.py` + `core/render_lifecycle.py` |

## 领域十：跨平台兼容、构建产物、零隐私与运维合规（D91–D100）

| 编号 | 检查维度 | 状态 | 关键依据与代码锚点 |
| --- | --- | --- | --- |
| D91 | 依赖零膨胀（`core/ibuaa.py` 完全复用既有 `cryptography` / `httpx`） | `[通过]` | `requirements.txt` 零新增外部库 |
| D92 | 开机自启与系统服务支持（Windows Registry / systemd / launchd） | `[通过]` | `core/autostart.py` / `service_cli.py` / `verify_native_service.py` |
| D93 | 发行标签/版本格式规范严格校验（`vX.Y.Z`） | `[通过]` | `scripts/check_release_format.py` 通过 |
| D94 | 隔离测试防外网越狱审计钩子（`socket.connect` + `winreg` 拦截） | `[通过]` | `scripts/test_isolated.py` 强制 `blocked_non_loopback_attempts == 0` |
| D95 | 全工作区/Git 对象敏感词与密钥正则零命中防线 | `[通过]` | `scripts/privacy_scan.py` 规则扫描 0 命中 |
| D96 | Docker 保数据升级与外部卷隔离路径安全 | `[通过]` | `Dockerfile` / `docker-compose.yml`（绝不覆盖 `.env` / 卷 / 相册 / 许可） |
| D97 | 开源第三方协议与免责双确认边界保持 | `[通过]` | `THIRD_PARTY_NOTICES.md` + `onboarding_acceptance.cjs` |
| D98 | 文档记忆与代码双同步机制落地（认知框架 + 注意力网） | `[通过]` | `COGNITIVE_FRAMEWORK.md` + `ATTENTION_NET.md` + `AGENTS.md` |
| D99 | 本地目录与同级 `../Github库` Git 身份/仓库严格区分边界 | `[通过]` | 确认仅 `../Github库` 含 `.git`，作者固定 `nixianren666` |
| D100 | 上游 `AutoBoya` / `AutoTD` / `UBAA` 协议基线同步核实 | `[通过]` | 2026-12-06 核对：`AutoBoya`/`AutoTD` 无变动；`UBAA` `ibuaa+JYDSIGN` 已完整对齐 |
