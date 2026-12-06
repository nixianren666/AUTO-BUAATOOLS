# v1.4.23 交付与验收记录（2026-12-07）

## 核心变更
1. **i北航原生认证与 `:8346 JYDSIGN` 仿真扫码一步签到**：
   - 新增 `core/ibuaa.py`（纯 Python 复用既有 `cryptography` 与 `httpx`，零新增依赖）：完整实现 `qywx.buaa.edu.cn` 企业配置（进程级缓存 + RSA-2048 分块 + AES-128-CBC/FNV-1a + 有界 zlib）及 `5006 -> 3004 -> 10 -> 2251 -> 131` 原生 OAuth2 取码；严格隔离 Windows 同端互斥三级降级重建，不清理有效 CAS 会话，也不将 `5006` 拒绝误判为 CAS 密码错误。
   - 更新 `core/domain.py` 与 `core/iclass.py`：`trusted_url` 放行 `qywx.buaa.edu.cn`（HTTPS 443）；`perform_signin()` 迁移至 `:8346/app/course/get_sign_secret.action` + `HMAC-SHA256("JYDSIGN" + taskid + nonce + "stu_scan_sign")` + `:8346/app/course/stu_scan_sign.action`，写入前先获取签名材料不占防重配额，401 自动刷新重试一次，严格区分 `failed` 与写后 `uncertain`，所有敏感签名与票据材料零落盘、零日志。
2. **项目认知框架、注意力网与 100 维全库排查修复**：
   - 新增 [`docs/architecture/COGNITIVE_FRAMEWORK.md`](../architecture/COGNITIVE_FRAMEWORK.md)、[`docs/architecture/ATTENTION_NET.md`](../architecture/ATTENTION_NET.md) 与 [`docs/audit/AUDIT_100_DIMENSIONS_20261206.md`](../audit/AUDIT_100_DIMENSIONS_20261206.md)，并在 `AGENTS.md` 建立强制查阅与动态更新机制。
   - 修复多项跨模块逻辑边界：`core/cas_transport.py` HTTP `401` 优先判别图形验证码、`core/cas.py` 键名引号与顺序兼容、`core/iclass.py` WebVPN `3xx`/HTML 登录页解包与 10 位时间戳归一化、`core/boya_client.py` `3xx` 触发会话过期、`core/td_client.py`/`core/td_scheduler.py` 写前 `TDPreSendError` 不锁 7 分钟、`core/scheduler.py` 读退避不饿死缓存课表窗口与会话过期联动重连、`server/app.py` `/api/signin` 异常非 500 结构化返回与 `/api/boya/refresh` 同步清理 `stale` 状态及限流错误清晰分类。
3. **版本与文档适配**：
   - 全套元数据同步升级至 `v1.4.23`（`core/version.py`、`installer/setup.iss`、`installer/version_info.txt`、`BUAA-Signin-mac.spec`、`BUAA-Signin.spec`、`server/static/index.html`、`README.md`）。

## 验证记录
- **本地全量隔离验收**（`scripts/test_isolated.py`）：604 项全部通过（0 失败、0 错误、0 跳过、0 非回环外网尝试，含全套浏览器交互测试 `test_ui_interactions`）。
- **版本格式校验**（`scripts/check_release_format.py --tag v1.4.23`）：通过。
- **零隐私泄露扫描**（`scripts/privacy_scan.py`）：工作树及全部 Git 历史对象敏感词命中 0 项、禁发路径 0 项。
- **服务器 `10.130.152.67` 保数据升级与只读实网联调**：保留原有 `.env`、数据卷及全部账号资料并备份数据卷，容器 `healthy`；只读验证 `qywx.buaa.edu.cn` 与 `:8346/app/course/get_sign_secret.action` 真实取回 `taskid` 与 32 位 `signSecret`（零写入提交）；实机浏览器全模块交互核验通过。
- **外部边界保留**：未在真实学校课程开课窗口下触发真实 `stu_scan_sign.action` 写入提交；客户端与服务器不承诺免风控、免识别或硬件永不故障。
