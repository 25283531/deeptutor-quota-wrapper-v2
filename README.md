# DeepTutor 零侵入多用户会员、悬浮球与支付回调方案 (v2 - 原生账号版)


> 部署/切流量/开真实支付前逐项执行 [docs/PREDEPLOY.md](docs/PREDEPLOY.md) 部署前清单。
本版本在 v1 基础上新增了对 **DeepTutor 原生账号** 的全自动识别，补齐了 **右上额度悬浮球** 与 **支付下单/幂等回调模块（支持 Mock 联调、易支付 Epay、虎皮椒 XunhuPay）**，全程不修改 DeepTutor 任何一行前后端源码。

## v2 新增核心能力

1. **原生账号验签识别 (`auth_utils.py` + `widget.js` + `sitecustomize.py`)**：
   - `DEEPTUTOR_JWT_SECRET` 验签 DeepTutor 原生 JWT（HS256/384/512，校验签名与 exp/nbf），浏览器透传的同域 Cookie（机构版 Cookie `dt_token` 优先，兼容 PocketBase `pb_auth` / JWT Cookie）及 `localStorage` 中的 JWT 经校验后才被采信。
   - 服务间使用 `INTERNAL_API_SECRET` 签名的短时身份头 `X-DT-Internal-Identity`（含时间戳与 nonce）透传 user_id；不再信任任何客户端自报 Header、`?user_id=` 查询参数或请求体 `user_id`，用户在 DeepTutor 首页登录后，悬浮球和 `/vip` 页面自动识别当前账号。
2. **零侵入右上额度悬浮球 (`frontend-injector` + `/vip/widget.js`)**：
   - 使用标准 `nginx:alpine` 的 `sub_filter` 在 HTML 的 `</body>` 前注入极简脚本（无需编译 `xcaddy`），并用 Shadow DOM 彻底隔离样式。
   - 实时显示当前会员等级与剩余 Token，低余额红点提醒，点击一键跳转 `/vip` 充值页。
3. **可插拔支付回调与幂等发卡 (`payment.py` + `PaymentOrder`)**：
   - 内置 `mock`（本地一键模拟支付）、`epay`（彩虹易支付）、`xunhu`（虎皮椒）三种收款模式，另有 `disabled` 支付关闭模式（部署第一层：建单/续付 503+审计、真实渠道回调验签后入迟到队列不自动履约、渠道参数可留空但占位密钥启动拒绝，见「支付关闭模式」）。
   - 订单履约采用幂等校验，已列回调路径（已 paid 重放、迟到队列唯一约束）下同一订单多次回调不重复加额度；并发履约的行锁/CAS 属批H3，未在此宣称；会员状态机按等级比较处理续费/升级/低等级购买（详见下方"商业模型与会员状态机"）。

## 快速联调与验证

1. 复制 `.env.example` 为 `.env`，用 `openssl rand -hex 32` 为 `INTERNAL_API_SECRET`、`ADMIN_API_KEY`、`DEEPTUTOR_JWT_SECRET`、`LITELLM_MASTER_KEY`、`UPSTREAM_OPENAI_API_KEY`、`EPAY_KEY`、`XUNHU_APPID`、`XUNHU_APPSECRET` 生成不少于 24 字符的强随机值（`DEEPTUTOR_JWT_SECRET` 须与 DeepTutor 原生 JWT 签发密钥一致），并将 `EPAY_API_URL` 从示例域名 `pay.example.com` 改为真实网关地址；任何空值或 `change-me-*` / `your-*` / `sk-your-*` / `sk-deeptutor-local-proxy-key` 占位值都会导致 `billing-service` 启动失败。本地联调显式设置 `PAYMENT_PROVIDER=mock` + `ALLOW_MOCK_PAYMENTS=true`（`.env.example` 默认 `false`）+ `PUBLIC_BASE_URL=http://localhost` + `SITE_ADDRESS=localhost`；公网可达组合（通配/域名 `SITE_ADDRESS` + mock）会被启动守卫拒绝（审计 H-3）。
2. 启动服务：`docker compose up -d --build`
3. 打开 DeepTutor 首页并登录原生账号，确认右上出现黑色圆角悬浮球并显示当前等级与余额。
4. 点击悬浮球进入 `/vip`，选择任意套餐点击“立即购买” → 在模拟收银台点击“模拟支付成功”，返回 `/vip` 即可看到余额与会员等级实时到账。
5. 部署第一层（不含真实支付）用 `PAYMENT_PROVIDER=disabled` + `ALLOW_MOCK_PAYMENTS=false` + 公网 `PUBLIC_BASE_URL` 上线，渠道参数可留空；正式上线收款时，在 `.env` 将 `PAYMENT_PROVIDER` 改为 `epay` 或 `xunhu`（并关闭 `ALLOW_MOCK_PAYMENTS=false`），填入真实商户参数、公网 `PUBLIC_BASE_URL` 与域名 `SITE_ADDRESS`；此时 mock 收银台/回调接口按配置返回 404（以 `ALLOW_MOCK_PAYMENTS=false` 且 provider 非 mock 为前提）；`/api/admin/*` 的内网来源限制依赖 Caddy 部署配置与 `ADMIN_ALLOWED_CIDRS`，管理口 IP 限制已随批H2 硬化（真实 IP 白名单+拒绝审计，见「身份/租约硬化（批H2）」）；公网可达部署必须配置 `ADMIN_ALLOWED_CIDRS`，否则启动拒绝。

## 部署与数据目录说明

- `DATA_ROOT`（默认 `./data`）：deeptutor / billing / redis / caddy 的持久化目录都绑定到 `${DATA_ROOT}/<service>`，可指向外置盘（如路由器测试用 `/data/deeptutor-quota-test/data`），不再使用顶层命名卷，备份/迁移直接复制该目录即可。
- `HTTP_PORT` / `HTTPS_PORT`（默认 80 / 443）：Caddy 对外映射端口，便于在 80/443 被路由器管理页（LuCI 等）占用时改用备用端口，如 `HTTP_PORT=18080 HTTPS_PORT=18443`。
- overlay 的 `sitecustomize.py` 会通过镜像 `site-packages` 中的 `.pth` 注入 `sys.path`，避免 DeepTutor 镜像内 supervisor 为后端进程覆盖 `PYTHONPATH=/app` 时钩子失效（1.7.5 实测）。
- 路由器/宿主已有 DeepTutor 时，新的测试栈使用独立 compose 项目名（如 `-p deeptutor-quota-test`）与独立数据目录，不影响现有容器。
- 本地用 `mock` 支付验证时，`PUBLIC_BASE_URL` 需保持 `http://localhost` 且 `SITE_ADDRESS=localhost`（启动守卫要求，审计 H-3），`mock` 收银台 `pay_url` 为相对路径并带服务端签发的一次性 HMAC token（绑定订单+金额，回调消费后失效）；请从本机 `http://localhost:<HTTP_PORT>` 访问，不要把 mock 栈暴露到局域网/公网。

## 商业模型与会员状态机

### 套餐与定价（单位 Token 价格按月卡 ≤ 加油包校验）

| SKU | 价格 | 发放 Token | 折算单价（元/百万 Token） | 有效期 | 等级与权益 |
|-----|------|-----------|---------------------------|--------|-----------|
| `pro_monthly` 专业版月卡 | ¥19.90 | 1,200,000 | 16.58 | 30 天（续费顺延） | 升/续 `pro`：可用 `tutor-fast`、`tutor-pro`，最大并发 5 |
| `max_monthly` 旗舰版月卡 | ¥99.00 | 8,000,000 | 12.38 | 30 天（续费顺延） | 升/续 `max`：可用 `tutor-fast`、`tutor-pro`，最大并发 15 |
| `pack_500k` 50 万 Token 加油包 | ¥9.90 | 500,000 | 19.80 | 永久有效 | 不改变会员等级 |
| `free` 体验版 | 免费 | 注册一次性赠 `SIGNUP_BONUS_TOKENS`（默认 50,000，可设 0 关闭） | — | 永久 | 仅可用 `tutor-fast`，最大并发 2 |

- **可交付模型单一来源**：LiteLLM 实际只暴露 `tutor-fast`、`tutor-pro` 两个模型；`TIER_POLICIES` 不再使用 `"*"` 通配或未接入模型名。`tests/test_membership.py` 会强制校验目录模型集合与 `litellm/config.yaml` 的 `model_name` 完全一致。
- **计费倍率**：`tutor-fast` ×1.0、`tutor-pro` ×2.0；未登记倍率的模型在已列两处路径（`/internal/check` 的模型校验与 `calc_weighted_tokens`）直接拒绝（fail-closed），不按 1.0 静默计费；未列调用路径不在此宣称范围内。扣费金额 = 实际 Token × 倍率，从余额扣除。
- **额度口径**：新用户首次建档一次性赠送由 `SIGNUP_BONUS_TOKENS` 控制（默认 50,000，设 `0` 关闭，负数/过大启动拒绝；改值只影响之后新建档、不追溯已建档余额，部署第一层白名单内测建议设 0 并实测新注册余额为 0）；月卡的发放在各自 SKU 的 `grant_tokens` 中一次性明确发放，**不存在自动按月重置/重复赠送**。管理员 `POST /api/admin/set_tier` 不再有 `grant_monthly_tokens` 字段，改为显式传入 `grant_tokens`（默认 0），重复调用不会凭空发额度。
- **会员状态机**（`billing-service/app/membership.py`）：
  - 归一：付费等级缺少到期时间或 `tier_expires_at <= now` 时自动降回 `free`（保留剩余 Token 余额，不删除流水）；`free` 无到期时间。
  - 续费：同等级购买时从原到期时间顺延 `tier_days`。
  - 升级：立即切换为新等级，并保留原等级剩余时长（新到期时间 = 原到期时间 + 新时长）。
  - 低等级购买延后权益：当前高等级未到期时购买低等级月卡，Token 立即到账，**不降级、不缩短剩余时长**；低等级权益排队保存（entitlement 事件 `deferred/queued`），高等级到期后自动接续生效。
  - 退款冲销：**仅支持全额退款，不支持部分退款**。退款回收该单快照发放的 Token（下限 0，已消耗无法回收的差额记 `debt_tokens` 欠账，后续发放先抵扣、管理员可豁免，审计 H-2），冲销该单 entitlement 事件并按剩余事件重算等级（如 max 退款后排队中的 pro 提前生效，无剩余权益则回落 `free`）；账本 `refund_reversal` 行记**实际回收量** `min(回收前余额, 应回收量)`，与余额实际变动对账一致，响应/审计同时保留应回收量 `clawback_tokens` 与实际回收量 `actual_clawback_tokens`。
  - 到期：`free` 档仍可继续使用 `tutor-fast`，剩余 Token 余额保留；前端展示 `tier_status`（`active` / `expired` / `free`）与带 UTC 偏移的 `tier_expires_at`。
  - 目前不提供自动续费/到期自动扣款；退款与开票流程需在上线前按运营政策补齐（见上线检查清单）。

## 上线前检查清单

- [ ] 完成 P0 修复并通过 `pytest -q`（含身份边界、账务幂等、回调绑定、流式计费与重试）
- [ ] 所有密钥使用强随机值，启动守卫无占位/空/短密钥告警；`PAYMENT_PROVIDER` 已切为真实渠道并关闭 `ALLOW_MOCK_PAYMENTS`
- [ ] 真实支付沙箱端到端通过：重复回调只发一次、金额/商户号/通道不一致拒绝、异步回跳可查到账
- [ ] 镜像 digest、`requirements.lock` 与配置提交一致；路由器/生产 `docker ps` 6 个服务均 `healthy`
- [ ] 定价与权益文案复核：月卡单价不高于加油包；未宣称未交付模型/功能；页面与 README 一致
- [ ] 备份任务已验证（`scripts/backup.sh` 可产出并校验归档），明确 RPO/RTO 与备份保留周期
- [ ] 域名 HTTPS、管理员接口仅内网/白名单可达、限速与访问审计就绪
- [ ] 准备退款/客诉/发票/服务变更通知口径与客服入口（当前系统仅提供订单与流水查询，退款需走支付渠道后台）
- [ ] 配置监控与告警：billing `/health`、litellm、redis、支付回调失败日志与扣费死信文件 `DEDUCT_DEAD_LETTER_PATH`

## 体验、安全与订单闭环（P1-8）

### `/vip` 页面与悬浮球状态体系

- **加载/失败/未登录**：额度、套餐、订单、流水加载时显示骨架屏；网络或接口失败显示页内错误卡片与“重试”按钮（不使用 `alert`）；未登录时显示登录说明、3 条权益与“前往 DeepTutor 登录”主 CTA，并禁用购买按钮。
- **状态提示**：低余额（≤5,000 Token）、会员 3 天内到期、体验版状态以 `alert` 横幅展示；`?paid=<order_no>` 回跳时自动轮询确认到账并弹出“支付成功，Token 额度已到账”Toast；待支付订单展示“去支付”按钮（调用 `/api/pay/resume` 仅为本人未过期订单重新获取支付链接），页面可见且存在待支付订单时每 10 秒静默刷新，`pageshow`（bfcache）与 `visibilitychange` 恢复时也会刷新。
- **订单状态**：`pending` 待支付 / `paid` 已支付 / `failed` 支付失败 / `closed` 已关闭 / `refunded` 已退款；订单记录带 `status_label`。时间统一标注北京时间（UTC+8），API 返回带 `+00:00` 的 UTC ISO 时间。
- **XSS 防护**：`vip.js` 渲染服务端数据（额度/套餐/订单/流水）时通过 DOM API 与 `textContent`，该文件不使用 `innerHTML` 拼接服务端数据（悬浮球 `widget.js` 的静态模板 `innerHTML` 不在此列、未拼接服务端数据）；`vip.html` 移除内联脚本与内联事件（`onclick`），脚本拆分为 `/vip/vip.js`、样式为 `/vip/vip.css`；mock 收银台已列动态字段（订单号/token/用户/标题/有效期）经 HTML 转义且无内联脚本，支付成功后 303 跳转 `/vip?paid=<order_no>`。
- **移动端与可访问性**：表格由 `.table-wrap` 包裹横向滚动并带 `<caption>`/`scope="col"`；按钮与链接最小高度 44px；状态色使用高对比度 `#15803d/#b45309/#b91c1c/#6b7280`，所有文本对比度 ≥4.5:1；页面提供 skip link、`aria-live`、`:focus-visible`、`prefers-reduced-motion` 与移动端两列指标布局。
- **悬浮球**：改为真实 `<button type="button">` 并带动态 `aria-label`；使用 `env(safe-area-inset-*)`、`z-index:9999`、480px 以下收起“充值”字样、支持 `prefers-color-scheme: dark`；轮询轻量接口 `/api/vip/summary`（不再拉取流水/订单）；请求超时 8s、失败指数退避并显示“暂不可用 · 点击重试”，页面隐藏时暂停定时器，未登录状态用中性灰点与“登录 / 开通”区分，红点仅表示余额不足。点击悬浮球同窗跳转 `/vip`。

### 安全响应头、限速与审计

- **响应头**：billing-service 中间件统一返回 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy`、`Permissions-Policy`、`Cross-Origin-Resource-Policy`；HTTPS 请求附带 HSTS。`/vip`、mock 收银台与 `/admin/usage` HTML 使用 CSP（`script-src 'self'`，无 `unsafe-inline` 脚本，脚本均外置同源文件）；`/api/*`、`/vip` 与 `/admin/usage` 返回 `Cache-Control: no-store`，静态 JS/CSS 返回 `no-cache`。Caddy 全站补充 `nosniff`、`Referrer-Policy`、移除 `Server`，并将 `/vip` 路由收窄为 `/vip` 与 `/vip/*`（不再匹配 `/vipfoo`）。
- **限速**（应用层单进程滑动窗口，`RATE_LIMIT_ENABLED` 默认开启；多副本部署请在网关或 Redis 层限速）：
  - `/api/pay/notify/*`：300 次/分钟/IP，超限返回 429 纯文本 `fail`
  - `/api/pay/create`、`/api/pay/resume`、`/api/pay/mock_checkout`：30 次/分钟/IP
  - `/api/admin/*`：60 次/分钟/IP；`/api/vip/*`：120 次/分钟/IP；`/vip` 与静态资源：180 次/分钟/IP
  - 超限响应带 `Retry-After`。
- **审计日志**（`audit_logs` 表）：已列动作（管理员 `set_tier` / `topup` / `refund_order` / `late_payment_resolve` / `debt_waive` 与订单履约 `order.paid` 等，见批H1 M-11 清单）记录操作者、动作、目标、摘要（脱敏后落库，见 L-7）与来源 IP；来源 IP 为受信代理链解析的真实 IP（批H2，仅 `TRUSTED_PROXY_CIDRS` 直连来源可透传 XFF，伪造不生效），仍不可单独作为身份依据；未列动作不宣称已审计。

### 订单闭环（超时 / 退款 / 对账）管理接口

以下已列接口在应用层经 `verify_admin` 校验 `X-Admin-Key`；应用层以受信代理链解析的真实 IP 校验 `ADMIN_ALLOWED_CIDRS`（H-5，批H2；未配置时仅回环/RFC1918 私网放行，公网部署未配置启动拒绝，非白名单拒绝并审计 `admin.rejected`）；Caddy 内网限制为纵深防御，部署时应同时配置 HTTPS 并实测：

| 方法与路径 | 说明 |
|-----------|------|
| `GET /api/admin/orders?status=&user_id=&limit=&offset=` | 订单列表（自动先关闭过期 pending 单），返回含 `status_label`、各 UTC 时间字段 |
| `POST /api/admin/orders/{order_no}/refund` | 人工退款登记，body `{"reason":"..."}`（legacy 订单另须 `confirm_legacy=true`，可带 `manual_clawback_tokens/manual_tier/manual_tier_days`）；仅 `paid` 可退、**仅全额退款（不支持部分退款）**，原子改为 `refunded`，按订单快照回收发放 Token（下限 0，账本 reversal 记实际回收量），冲销该单 entitlement 并重算等级，记录 `refunded_at/refund_reason/refund_amount_fen` 与审计；返回 `clawback_tokens`（应回收）、`actual_clawback_tokens`（实际回收）、`tier_unchanged` 与重算后 `tier/tier_expires_at` |
| `GET /api/admin/reconcile?date=YYYY-MM-DD` | 按订单创建时间（UTC 自然日）汇总：状态计数、各渠道支付/退款金额与净额 |
| `GET /api/admin/reconcile/export?date=YYYY-MM-DD` | 导出对账 CSV（UTF-8 BOM，公式注入防护：以 `=/+/-/@` 开头的单元格加 `'` 前缀） |
| `GET /api/admin/audit?action=&limit=` | 查询审计日志 |
| `GET /api/admin/late_payments?status=queued` | 迟到付款异常队列（含 `age_seconds/overdue`，24h 处置目标） |
| `POST /api/admin/late_payments/{order_no}/resolve` | 人工处置迟到付款：`action=fulfill` 按快照履约 / `action=refund_mark` 登记渠道已退款 |
| `POST /api/admin/users/{user_id}/debt/waive` | 豁免退款欠账 `debt_tokens`（H-2）：body `{"amount_tokens":123,"reason":"..."}`，缺省豁免全部，超额 400；账本 `debt_waive` + 审计 `admin.debt_waive` |

- 订单新增 `expire_at`（创建时 = 当前时间 + `ORDER_TTL_MINUTES`，默认 120 分钟，审计 TTL 放宽）、`closed_at`、`refunded_at`、`refund_reason`；启动时 `init_db()` 自动为旧库补列（SQLite/PostgreSQL 通用 `ALTER TABLE ADD COLUMN`）。

### 价格版本、权益账本与迁移（批1）

- **价格版本表 `pricing_versions`**：SKU 价格/发放/等级/天数与模型倍率以 JSON 快照存版本行；当前 config 播种为 `v1`，config 调价后下一次建单/扣费自动生成新版本（`v2`…），旧版本保留不改。订单建单写入 `pricing_version/amount_fen/grant_tokens/snapshot_tier/snapshot_tier_days/provider` 快照，**履约与退款回收以订单快照为准**，后续调价不影响已建订单。扣费账本 `token_ledgers` 写入当时 `pricing_version` 与 `multiplier` 快照。
- **Entitlement 账本 `entitlement_events`**：履约写 `grant/deferred` 事件，当前等级由未冲销事件按序重放重算（同档续费顺延、升级保留剩余时长、低等级排队接续、退款冲销后回落）；排队接续记 `consume`、到期记 `expire`、退款记 `refund_reversal`。历史/管理员既有等级首次写事件时固化为 `baseline`（只确证等级与到期，不伪造来源）；管理员 `set_tier` supersede 既有事件并写 `manual` 事件。
- **H1 支付硬化（已落地）**：`paid_amount_fen/callback_count/last_callback_at/late_payment_status/refund_amount_fen/refund_trade_no` 已启用（见下「支付硬化（批H1）」）。
- **迁移（幂等）**：`init_db()` → `migrate_db()` 建新表、为旧表逐列补齐（SQLite/PostgreSQL 通用），可重复执行。回填规则：历史订单/账本 `pricing_version='legacy'`；快照列（`grant_tokens/snapshot_tier/snapshot_tier_days/multiplier`）无法确证留 `NULL`，**不按当前 config 伪造**；账本 `entry_type` 历史行置 `usage`。无快照的 legacy 订单履约/退款回退当前 config（与批1 前行为一致）。
- **备份与回滚**：迁移前先备份——SQLite 复制 DB 文件或跑 `scripts/backup.sh`（见下文），PostgreSQL 用 `pg_dump` 导出。回滚 = 停服务后恢复备份并切回上一版代码/镜像；新增表与列为纯增量，旧代码忽略新列也可运行，但批1 后产生的快照/事件数据在旧代码下不被使用，恢复备份是唯一完整回滚。
- 过期 pending 单会在查询额度、创建/续付订单、管理查询、收银台打开时被原子置为 `closed`；关闭后的订单不可续付、不可打开收银台；若仍收到支付成功回调（迟到付款），不自动履约/退款，进异常队列人工处置（见下）。
- 退款只做站内 Token 回收、entitlement 冲销与状态留痕，**仅全额退款、不支持部分退款**，真实资金退款需在支付渠道后台操作后在此登记；等级按剩余 entitlement 事件自动重算，无需再用 `set_tier` 单独调整（管理员直设仍为权威覆盖，会 supersede 既有事件）。
- **已知缺口状态（批H1 更新）**：
  - **legacy 订单退款（H1 已给正式处置，关闭自动放行风险）**：legacy 退款必须管理员显式 `confirm_legacy=true`（未确认 409 不改状态），可传 `manual_clawback_tokens`（人工核对实际发放量，不再回退 config）与 `manual_tier/manual_tier_days`（人工等级处置，写 manual 事件）；响应带 `legacy/legacy_warning`，审计记 `legacy/confirm_legacy/manual_*`。剩余：历史订单本身无快照的事实不变，未传手工值时仍回退 config 且等级不自动重算，靠人工核对兜底。
  - **Postgres 真组件（H1 已验证一轮）**：`tests/test_postgres_h1.py` 在 embedded PostgreSQL 16.2 上验证迁移幂等（含重复 trade_no 去重）、唯一索引、迟到入队、人工履约、退款冲销；该测试需 `DT_PG_TEST_URL` 才运行，CI 未配置时跳过。生产 PG 的并发/连接池语义仍属 H3 范围，未宣称全面验证。
  - **批H3 待办（次要，只登记）**：读路径 `get_or_create_user` 内 recompute 并发写竞争；queued 事件窗口整体已过期时直接转 `expired`（未经历 consume）的状态/留痕口径；退首单（同档多单退最早一单）后到期时间提前的用户文案说明。

### 支付硬化（批H1）

- **resume 通道绑定**：续付（`/api/pay/resume`、建单幂等重放、mock 收银台）必须与订单建单 `provider` 一致；配置已切换通道时拒绝（409）并审计 `pay.resume_provider_mismatch`，不用新通道生成链接。
- **回调统一校验**：签名与成功状态后依次校验订单存在、通道一致、商户号、金额与建单快照 `amount_fen` 精确一致、`trade_no` 未绑定其他订单；每次成功回调递增 `callback_count` 并记 `last_callback_at`，拒绝审计 `pay.callback_rejected`（含 reason）。已 paid 重放幂等回 success 不重复发放。
- **迟到付款异常队列**：过期/`closed`/`failed` 订单收到成功回调不自动履约、不自动退款，写 `late_payment_cases` 队列并置 `late_payment_status=queued`、`paid_amount_fen`，回网关 success 停止重试；重复迟到回调幂等（队列唯一、计数递增）。管理员 `GET /api/admin/late_payments` 看队列（含 `age_seconds/overdue`，24 小时处置目标；无外部告警通道，靠巡检 `overdue` 字段与审计），`POST /api/admin/late_payments/{order_no}/resolve` 二选一：`fulfill` 按订单快照人工履约，或 `refund_mark` 登记渠道已退款（`refund_amount_fen/refund_trade_no`）；同动作重复处置幂等、改处置方式 409。
- **trade_no 唯一**：`payment_orders.trade_no` partial unique index（空值不冲突，SQLite/PostgreSQL 通用）；迁移时历史重复流水号保留最早一单原值、其余追加 `#dup-<order_no>` 后缀不丢数据，空字符串归一为 NULL。
- **建单幂等键**：`POST /api/pay/create` 支持 `Idempotency-Key` 头（`vip.js` 同 SKU 重试复用同一 key）；同用户同 key 同 SKU 返回原订单（pending 重新给支付链接、paid 返回回跳），同 key 不同 SKU 409 冲突并审计。key 保留至订单 paid/refunded，订单 closed/failed 时释放可复用。
- **退款欠账 debt_tokens（审计 H-2）**：仅全额退款；应回收量超出余额的已消耗差额记入用户 `debt_tokens`（账本 `debt_accrual`、退款响应 `debt_tokens_increment/debt_tokens`、审计含 `debt_increment`）。后续经已列路径的发放（订单履约含迟到人工履约、管理员 `topup`/`set_tier` 的 `grant_tokens`）先抵扣 debt 再入余额，抵扣写账本 `debt_offset` 行（`grant = offset + net` 对账），响应/审计含 `debt_offset/net_grant`。管理员 `POST /api/admin/users/{user_id}/debt/waive` 可部分/全部豁免（账本 `debt_waive` + 审计）。`/api/vip/me|summary` 返回 `debt_tokens`，前端有欠账时展示。迁移幂等为 `user_quotas` 补 `debt_tokens` 列（server_default 0，历史用户 0）。
- **审计并入项（H1，编号以本段映射表为权威（PM 拍板））**：真关闭（本 PR 实现+测试）：TTL 放宽+L-17、H-2、M-4（挂卷部分，重放仍 open 留 H3）、M-6（带时间字段时）、M-7、M-11（已列操作）、L-3（refunded 回调 ack）、L-7（审计 detail 脱敏）、L-12。仍 open（未关闭、不得记为已关闭，见下「仍 open 登记」）：`create_order` 异常透出、回调 body 大小上限、CSRF 防护；另 H-5/H-6 全量归 H2、M-4 重放归 H3。
  - TTL 放宽 + L-17：`ORDER_TTL_MINUTES` 默认 30→120（可配置，`.env.example`/compose 同步）；前端待支付倒计时以服务端 `expire_at` 为准显示剩余时长，过期订单 resume/收银台明确提示「请重新下单」；迟到付款窗口口径不变（过期后成功回调入异常队列）。
  - M-6 回调时间窗：`PAYMENT_CALLBACK_WINDOW_SECONDS`（默认 900）校验回调 `timestamp/notify_time/pay_time/time/ts` 字段偏差，超窗拒绝并审计 `pay.callback_rejected`（reason=callback_timestamp_out_of_window）；渠道未带时间字段时本项不拦截（无时间可校验），仅靠签名 + `trade_no` 唯一 + 已 paid 幂等防重放，不宣称时间窗全覆盖。
  - M-7 订单号熵：`DT` + 14 位时间 + 16 位十六进制随机（64bit，`secrets`），不可预测/枚举。
  - M-11 管理员写审计（限下列已列操作）：`set_tier/topup/refund_order/late_payment_resolve/debt_waive` 写操作均审计（含 debt 抵扣/豁免量）。
  - L-3 已退款订单回调：`refunded` 订单收到成功回调回 success 止网关重试（不重复发放），审计 `pay.callback_after_refund`。金额展示分→元统一 `fen_to_yuan` 为顺带一致性改进，不对应审计编号。
  - L-7 日志脱敏：审计 detail 落库前脱敏，`sign/hash/token/secret/key/password` 值全打码，`trade_no/refund_trade_no` 只留首尾。
  - L-12 配置报错可操作：已列启动守卫报错含变量名与修正方法（限已覆盖变量，未列不宣称）；已列整数环境变量非法值给出 `.env` 修正指引。
  - M-4 死信挂卷：`DEDUCT_DEAD_LETTER_PATH` 默认 `/data/litellm/dt_deduct_dead_letter.jsonl`，compose 挂载 `${DATA_ROOT}/litellm:/data/litellm` 持久卷（备份随 DATA_ROOT 覆盖）；回调插件启动校验目录可写，不可写仅 error 告警、不阻断网关启动（告警未处置时死信仍可能丢失，须巡检日志）；死信重放工具留批H3。
- **审计分诊映射表（批H1，真落地对照）**：

  | 分诊编号 | 分诊定义 | 实现位置/测试 | 状态 |
  |---|---|---|---|
  | TTL 放宽 | 订单有效期过短，`ORDER_TTL_MINUTES` 默认 30→120 分钟 | `config.py` 默认 120、`.env.example`/compose 同步；`test_h1_audit_items.py::test_order_ttl_default_relaxed_to_120` | 真关闭 |
  | L-17 | 前端倒计时/过期提示与 TTL 不一致 | `vip.js` 以服务端 `expire_at` 倒计时、过期提示重新下单；`test_resume_expired_order_prompts_reorder` | 真关闭 |
  | H-2 | 退款已消耗差额无欠账记录 | `debt_tokens` 列+迁移、退款记债/发放抵扣/管理员豁免（`main.py`/`database.py`）；`test_refund_consumed_tokens_accrue_debt_and_next_grant_offsets`、`test_admin_grant_offsets_debt_and_waive`、`test_debt_tokens_migration_idempotent` | 真关闭（并发抵扣竞态归 H3） |
  | M-4 | 扣费死信未落持久卷 | 默认 `/data/litellm/dt_deduct_dead_letter.jsonl`+compose 挂卷+启动可写校验；`test_dead_letter_on_persistent_volume` | 挂卷真关闭；重放仍 open（批H3） |
  | M-6 | 回调无时间窗防重放 | `PAYMENT_CALLBACK_WINDOW_SECONDS`（默认 900）校验已列时间字段、超窗拒绝审计；`test_callback_timestamp_window` | 真关闭（限带时间字段的回调；无时间字段靠签名/trade_no 唯一/paid 幂等） |
  | M-7 | 订单号可预测/可枚举 | `DT`+14 位时间+16 位十六进制随机（64bit，`secrets`，`main.py` create_order）；`test_order_no_entropy_and_amount_format` | 真关闭 |
  | M-11 | 管理员写操作审计不全 | 已列操作 `set_tier/topup/refund_order/late_payment_resolve/debt_waive` 审计；`test_h1_audit_items.py`/`test_h1_payment_hardening.py` 相关用例 | 真关闭（限已列操作，未列不宣称） |
  | L-3 | 已退款订单回调 ack（refunded 回 success 止网关重试） | `main.py` 回调处理审计 `pay.callback_after_refund`；`test_refunded_callback_acknowledges` | 真关闭 |
  | L-7 | 审计 detail/日志敏感值未脱敏 | `_redact_detail` 落库前脱敏（签名/密钥类打码、trade_no 留首尾）；`test_audit_detail_redaction` | 真关闭（限审计 detail 落库路径） |
  | L-12 | 配置校验报错不可操作 | 已列守卫报错含变量名/修正方法（限已覆盖变量）；`test_config_errors_actionable` | 真关闭 |
  | H-5 | 管理口 IP 限制完整硬化 | 批H2：真实 IP 白名单+拒绝审计（见批H2 段） | 真关闭（批H2） |
  | H-6 | ASGI 层支付测试全覆盖 | 热修骨架+H1 核心路径+批H2 全权限冒烟矩阵（`test_h2_identity_lease.py`） | 真关闭（批H2，限已列接口矩阵） |
  | 无编号登记-1 | `create_order` 异常原文透出前端 | 批H2 通用错误文案+服务端日志（见批H2 段） | 真关闭（批H2，H3 复核） |
  | 无编号登记-2 | 回调 body 无大小上限 | 批H2 body 上限 413+审计（见批H2 段） | 真关闭（批H2，H3 复核） |
  | 无编号登记-3 | cookie 鉴权写接口无 CSRF 防护 | 批H2 CSRF 自定义头+Origin 校验（见批H2 段） | 真关闭（批H2，H3 复核） |

  注：金额展示分→元统一 `fen_to_yuan` 为顺带一致性改进，不对应任何审计编号（L-3 仅指已退款订单回调 ack）。
- **仍 open 登记（H1 时点）已随批H2 关闭**：`create_order` 异常透出、回调 body 大小上限、CSRF 防护三项均已在批H2 实现+测试（见下「身份/租约硬化（批H2）」映射表），H3 复核；H-5/H-6 全量同批关闭。M-4 死信重放仍 open 留批H3。
- **批H1 exit criteria**（下列打勾仅覆盖已列真关闭项；上列三项 open 不属 H1 关闭范围）：
  - [x] resume 绑定 provider、迟到队列、trade_no 唯一、建单幂等键、legacy 正式处置
  - [x] TTL 默认 120 分钟 + 前端倒计时/过期提示一致（L-17）
  - [x] debt_tokens 记账/抵扣/豁免 + 账本审计（H-2）
  - [x] M-6/M-7/M-11/L-3/L-7/L-12 实现并登记（见上）
  - [x] M-4 死信落持久卷 + 启动可写校验（重放留 H3）
  - [x] 支付核心路径经 ASGI 层测试（建单幂等/回调/迟到入队/resume 拒绝）
  - [x] 全量测试通过（含 embedded PG 真组件一轮，CI 无 PG 时该项跳过）
  - [ ] CI 以最新 head 绿
  - [ ] 小江审核通过后由小光验收合并
- **迁移/回滚/备份（H1 增量）**：迁移幂等新增 `late_payment_cases` 表、`idempotency_key` 列与两个唯一索引，可重复执行；回填仅空 trade_no→NULL 与重复 trade_no 加后缀，不伪造其他历史。迁移前备份同批1（SQLite 复制文件/`scripts/backup.sh`，PostgreSQL `pg_dump`）；回滚恢复备份并切回上一版，新增表/列/索引为纯增量旧代码可忽略，但迟到队列与幂等数据在旧代码下不被使用。


### 身份/租约硬化（批H2）

- **fail-closed**：billing 不可达时 overlay 守卫路径与 LiteLLM pre_call 均拒绝新的额度消耗调用（503/402），不再降级放行；已开始流式不经事前检查可完成，非守卫（非模型）页面不受影响。守卫路径身份校验失败拒绝不放行。metadata 不可信字段不作计费依据：`dt_user_id/dt_lease_id/dt_deduct_id/dt_prompt_est` 须带 HMAC 签名（`dt_meta_sig`，pre_call 签发）才采信，metadata 内 headers 一律忽略，身份只认签名头。
- **租约续期**：LiteLLM pre_call 占槽后启动续期任务，每 `LEASE_REFRESH_INTERVAL_SECONDS`（默认 60）调用 `/internal/refresh_slot`，成功/失败事件取消；续期间隔必须小于 `LEASE_TTL_SECONDS`，billing 与 LiteLLM 两侧启动校验、不满足拒绝启动。单租约最大总时长 `LEASE_MAX_LIFETIME_SECONDS`（默认 3600）与最大续期次数 `LEASE_MAX_REFRESH_COUNT`（默认 60）任一超限：服务端拒绝续期并释放槽位、客户端停续期任务并 error 告警，防僵尸长流式永久占槽。租约过期释放后 refresh 返回 False 停任务并告警；过期租约在下次 acquire 时清理释放。
- **管理员真实 IP（H-5）+ XFF 受信代理**：真实 IP 仅当直连来源在 `TRUSTED_PROXY_CIDRS` 内才解析 X-Forwarded-For，从链尾剥离受信代理取首个非受信地址，伪造链首不生效；审计/限速/管理口共用同一真实 IP。`TRUSTED_PROXY_CIDRS` 默认仅回环（`127.0.0.0/8,::1/128`，compose 同默认）；部署时必须显式填 Caddy 容器所在网段（`docker network inspect` 查实际子网），切勿填整个 RFC1918，否则同私网任意来源可伪造 XFF。`ADMIN_ALLOWED_CIDRS` 配置时必须命中；未配置仅回环/RFC1918/ULA 放行；公网可达部署未配置白名单启动拒绝。非白名单/密钥错误拒绝并审计 `admin.rejected`。
- **JWT exp/iss/aud + canonical uid 单 claim**：`exp` 必填且须数值型，无 exp/过期拒绝；`DEEPTUTOR_JWT_ISSUER`/`DEEPTUTOR_JWT_AUDIENCE` 配置后必须精确匹配（aud 支持数组），**为空表示不校验 iss/aud，不宣称已校验**（原生签发未确认前登记口径，部署确认后应填）。uid 只认 `DEEPTUTOR_JWT_UID_CLAIM`（批N0 机构版实测默认 `uid`）单 claim，不再多 claim 兜底；**存量迁移提醒**：切换前核对原生签发实际 claim，存量 uid 由其他 claim 派生时先做 user_id 映射迁移或将配置改为实际 claim 名，否则用户被拆成新计费主体。billing 与 overlay 两侧一致。
- **内部接口防重放**：`/internal/check|deduct|release_slot|refresh_slot` 须带 `X-DT-Timestamp`+`X-DT-Nonce`+`X-DT-Signature`（HMAC 绑定方法/路径/body 哈希），时间窗 `INTERNAL_REPLAY_WINDOW_SECONDS`（默认 300），nonce 缓存过期取 `max(now, ts)+window`（+1 秒边界余量），未来时间戳签名在全部有效期内 nonce 不提前失效、窗内重放拒绝；nonce 单进程缓存（单 worker 口径，多副本共享存储登记 H3）；仅密钥无签名一律拒绝。overlay/LiteLLM 客户端已同步签名。
- **非 ASCII 头**：身份/Authorization 头含非 ASCII 安全拒绝不崩不绕过；非 ASCII uid 经 b64url 签名令牌承载。
- **金额字段强制**：回调金额仅接受 ASCII 十进制字符串（无符号/指数/千分位/前导零，小数至多 2 位）或 int 元，float/bool/非 ASCII 数字拒绝（缺失拒绝为 H1 已有）。
- **H1 仍 open 三项关闭**：① `create_order` 网关异常改通用文案「支付网关暂不可用，请稍后重试」，异常原文只进服务端日志；② 回调 body 上限 `PAYMENT_CALLBACK_MAX_BODY_BYTES`（默认 16384，含 query 与 chunked 流式累计），超限 413+审计 `pay.callback_rejected`（reason=body_too_large）；③ cookie 鉴权写接口（建单/resume）CSRF：要求自定义头 `X-DT-Requested-With: fetch`（vip.js 已带）且 Origin/Referer 若带必须同源，Bearer/内部签名豁免。
- **敞口公式+数值上限**（额度真预留延后期间，内部/沙箱口径）：单用户最坏敞口 = 最高档并发（15）× 单请求最大输出 `MAX_SINGLE_REQUEST_OUTPUT_TOKENS`（默认 32000，LiteLLM pre_call 钳制 `max_tokens`）× 最高倍率（2.0）= **960,000 加权 Token**；最坏超额 = 敞口 − 最低余额门槛 `MIN_BALANCE_THRESHOLD_TOKENS`（默认 5000，占槽调用余额须达门槛）= **955,000**。守卫：敞口超过 `MAX_EXPOSURE_TOKENS_PER_USER`（默认 1,000,000）启动拒绝，处置顺序先降并发、其次降单请求最大输出，仍超限阻断扩围并告警，恢复后人工确认再放开。批0+1+H1+H2+H3 全过前不扩大真实支付。
- **审计分诊映射表（批H2，真落地对照）**：

  | 分诊编号 | 定义 | 实现/测试 | 状态 |
  |---|---|---|---|
  | fail-closed | billing 不可达降级放行 | overlay+LiteLLM 拒绝新调用；`test_sitecustomize_billing_unreachable_fail_closed`、`test_litellm_pre_call_billing_unreachable_fail_closed` | 真关闭 |
  | metadata 信任 | metadata 字段作计费依据 | dt_* HMAC 签名才采信、metadata headers 忽略；`test_metadata_untrusted_not_billing_basis` | 真关闭 |
  | 租约续期 | 长流式租约过期误杀 | pre_call 续期任务+事件取消；`test_lease_refresh_loop_and_stop` | 真关闭 |
  | 租约续期上限（H2 阻塞） | 无限续期永久占槽、续期间隔可 ≥TTL | 最大总时长/次数双封顶（服务端释放+客户端停任务告警）、间隔<TTL 两侧启动拒绝；`test_lease_refresh_caps_server_side`、`test_lease_refresh_interval_startup_guard`、`test_lease_refresh_loop_cap_stops_and_alerts` | 真关闭 |
  | 受信代理默认过宽（H2 阻塞） | compose 默认整个 RFC1918 可透传 XFF | 默认收窄仅回环、部署显式填 Caddy 网段；`test_trusted_proxy_default_loopback_only` | 真关闭 |
  | nonce 未来时间戳（H2 阻塞） | nonce 按 now+window 过期，未来 ts 签名仍有效时可重放 | 过期改 max(now,ts)+window；`test_nonce_future_timestamp_replay_rejected` | 真关闭 |
  | H-5 | 管理口 IP 限制 | 真实 IP 白名单+拒绝审计+公网未配置启动拒绝；`test_admin_real_ip_and_xff_spoof` | 真关闭 |
  | XFF 受信代理 | XFF 首地址无条件信任 | 受信链尾剥离、默认仅回环；`test_security_http.py`+H2 用例 | 真关闭 |
  | JWT exp/iss/aud | exp 可缺、iss/aud 不校验、多 claim 兜底 | exp 必填、iss/aud 配置化（空不校验登记）、单 claim；`test_jwt_exp_required_and_iss_aud`、`test_canonical_uid_single_claim` | 真关闭（iss/aud 以配置为准） |
  | 内部防重放 | 内部接口可重放 | 时间戳+nonce+HMAC 绑定 body、nonce 过期覆盖未来 ts；`test_internal_replay_protection_via_asgi`、`test_nonce_future_timestamp_replay_rejected` | 真关闭（nonce 单进程，多副本 H3） |
  | 非 ASCII 头 | 非 ASCII 身份头崩溃/绕过 | 安全拒绝+b64url 承载；`test_non_ascii_identity_header_safe` | 真关闭 |
  | 金额格式强制 | 回调金额格式宽松 | ASCII 十进制严格格式；`test_amount_format_strict` | 真关闭 |
  | H-6 全量 | ASGI 权限覆盖不全 | 全权限冒烟矩阵（未登录/普通/管理员/内部）；`test_asgi_permission_matrix` | 真关闭（限已列接口） |
  | 敞口公式 | 超额敞口无公式/上限 | 公式+数值守卫+max_tokens 钳制+最低余额门槛；`test_exposure_formula_and_cap` 等 | 真关闭 |
  | 无编号登记-1 | create_order 异常透出 | 通用文案+日志；`test_create_order_generic_error` | 真关闭（H3 复核） |
  | 无编号登记-2 | 回调 body 无上限 | 413+审计；`test_callback_body_limit_413_audit` | 真关闭（H3 复核） |
  | 无编号登记-3 | cookie 写接口无 CSRF | 自定义头+Origin；`test_csrf_cookie_write` | 真关闭（H3 复核） |
  | M-4 重放 | 死信重放工具 | 未实现 | 仍 open（批H3） |

- **批H2 exit criteria**：
  - [x] fail-closed（billing 不可达拒绝新调用、已开始流式可完成、非模型页不受影响）+ metadata 不作计费依据
  - [x] 租约续期/过期释放；续期最大时长/次数封顶、间隔<TTL 启动校验（H2 阻塞修复）
  - [x] 受信代理默认仅回环、部署显式填 Caddy 网段（H2 阻塞修复）
  - [x] nonce 过期覆盖未来时间戳、窗内重放拒绝（H2 阻塞修复）
  - [x] H-5 管理员真实 IP 白名单+拒绝审计；XFF 仅受信代理链
  - [x] JWT exp 必填、iss/aud 配置化、canonical uid 单 claim+存量迁移提醒
  - [x] 内部接口 nonce/时间窗防重放
  - [x] 非 ASCII 身份头安全拒绝/编码
  - [x] 回调金额格式/类型强制
  - [x] H-6 ASGI 全权限冒烟矩阵
  - [x] 敞口公式文档化+数值上限守卫（960,000/955,000，内部/沙箱口径）
  - [x] H1 三项关闭：create_order 通用文案、回调 body 413+审计、CSRF
  - [x] 全量测试通过
  - [ ] CI 以最新 head 绿
  - [ ] 小江审核通过后由小光验收合并

### 并发与审计事务（批H3）

- **履约行锁/CAS**：订单认领条件 UPDATE（pending→paid，迟到 queued→paid）原子 CAS，并发回调只一笔发放（权益事件 `source_key` 唯一兜底）；同用户写路径 PG `SELECT ... FOR UPDATE` 行锁，SQLite 靠 WAL+busy_timeout 写锁+CAS。并发回调测试覆盖。
- **管理员写+审计同事务**：`set_tier/topup/debt_waive/refund/late_resolve/dead_letter` 写与审计同一事务提交，审计失败整体回滚（set_tier 原两次 commit 已合并）。
- **读路径转移并发**：`get_or_create_user` 重算行锁+转移事件唯一约束撞冲突回滚重读，读路径不抛错。
- **排队权益到期**：queued 窗口整体已过期直接转 `expired`、不激活、记 `expire` 留痕；退首单到期提前文案：退款后等级到期按剩余权益重算可能提前，`/api/vip/me` 权益列表可见各段状态/到期（M-9）。
- **欠账并发**：debt 抵扣 CAS（期望 debt 值条件更新、冲突重读重试），豁免条件更新防超豁免；并发发放总抵扣不超 debt。
- **第二次迟到 trade_no**：迟到队列已有首笔流水时，二次回调不同 trade_no 疑似第二笔付款，拒绝+审计 `pay.late_second_trade_no_rejected`，不覆盖首笔、不自动处置，人工核对。
- **M-3 同步阻塞**：支付回调同步 DB 处理与 litellm 死信文件写经 `asyncio.to_thread` 移出事件循环；nonce DB 校验同样 to_thread。同步端点（def）由框架线程池执行。
- **M-4 死信重放/终释放**：`GET /api/admin/dead_letters` 列待处理；`POST /api/admin/dead_letters/action`（`action=replay|abandon`）重放按账本幂等键补扣（已入账跳过、不双扣）、终释放标记放弃；sidecar 状态文件记录已处理 request_id。毒丸隔离：遍历先过滤已处置、replay 跳过畸形记录（坏 JSON/payload 非 dict/缺 id/token 不可解析）再凑满 limit，畸形记录单列 `malformed_records` 且可 abandon 终释放（合成状态键），单条落账失败只回滚本条不阻塞其余。compose billing 与 litellm 共用死信卷。非阻塞残余登记：abandon 无选择器（按 limit 顺序处置，不能指定单条/筛选，后续加选择器）；死信文件含非法 UTF-8 时列表接口可能 500，后续读取改 `errors="replace"` 容错。
- **M-5 Caddy/HTTPS**：安全头补齐（X-Frame-Options/Permissions-Policy/HSTS）、请求体上限 10MB、管理口仅内网来源。HTTPS 启用口径（不部署）：`SITE_ADDRESS` 填真实域名时 Caddy 自动签发证书；`:80`/localhost 下 HSTS 被浏览器忽略，不宣称已启用 HTTPS。部署核对：域名解析→SITE_ADDRESS=域名→证书签发日志→`curl -I https://域名` 核对 HSTS/安全头→mock 守卫确认公网组合拒绝。
- **M-8 PG 索引**：订单（用户/创建时间、状态/过期、对账）、账本（用户/创建时间、类型/创建时间）、权益（用户/状态）、审计（actor/创建时间）、nonce（过期）索引补齐，迁移 `CREATE INDEX IF NOT EXISTS` 幂等，embedded PG 实跑。
- **M-9 过期可见**：`/api/vip/me` 返回权益段列表（tier/status/起止/expired）与订单 expired 标记+迟到付款联系客服文案。
- **M-10 日志/metrics**：HTTP 结构化 JSON 日志（method/path/status，不含密钥）；`GET /metrics`（管理员鉴权）Prometheus 文本：进程计数（多副本各自计数、抓取端求和，登记口径）+ 迟到队列/待支付 gauge 现查。
- **nonce 多副本**：`internal_nonces` 表 DB 唯一约束为共享权威，内存缓存仅同进程快速拒绝；DB 不可用降级内存+告警+metrics 计数（单进程口径登记，不宣称多副本防重放）。
- **iss/aud 填值**：`.env.example` 占位+注释，实际值待 DeepTutor 原生签发确认（不编造）。部署核对：原生登录抓真实 JWT 解 payload 核对 iss/aud/uid claim→填 `DEEPTUTOR_JWT_ISSUER/AUDIENCE/UID_CLAIM`→重启→真实登录验 `/api/vip/me`→旧 token 过期后复验；为空=不校验，不宣称已校验。
- **canonical claim 存量核对**：`GET /api/admin/uid_audit` 与 `scripts/audit_uids.py` 只读统计存量 uid 形态（空/超长/空白/邮箱样）与样本；切换 claim 前对照原生签发，不一致先做 user_id 映射迁移。
- **同 lease_id 重复 acquire 幂等（登记并入）**：租约仍有效时重复 acquire 直接成功，不重置 meta（创建时间/续期次数保留）、不延长到期、不重复占槽（并发上限已满也幂等成功）；过期后同 id 正常新占。
- **审计分诊映射表（批H3，真落地对照；编号明细不在仓库的 L 项按本表定义登记）**：

  | 编号 | 定义 | 实现/测试 | 状态 |
  |---|---|---|---|
  | 履约 CAS | 并发回调双发 | 条件 UPDATE 认领+source_key 唯一；`test_concurrent_fulfill_only_once`、PG 并发用例 | 真关闭 |
  | 审计同事务 | 管理写与审计分开提交 | 单事务+审计失败回滚测试 | 真关闭（已列操作） |
  | 读路径并发 | recompute 转移竞争 | 行锁+唯一冲突回滚重读；并发读测试 | 真关闭 |
  | queued 过期 | 排队窗口整体过期口径 | 直接 expired+expire 留痕测试 | 真关闭 |
  | debt 并发 | 抵扣/豁免竞态 | CAS+条件更新；并发抵扣测试 | 真关闭 |
  | 迟到二次 trade_no | 第二笔付款覆盖首笔 | 拒绝+审计测试 | 真关闭（人工核对口径） |
  | M-3 | 同步阻塞事件循环 | 回调/死信写/nonce to_thread；资产断言 | 真关闭（已列路径） |
  | M-4 重放 | 死信无重放/终释放 | 接口+sidecar 幂等+审计测试 | 真关闭 |
  | M-5 | Caddy HTTPS/安全头/来源限制 | 安全头/体上限/内网管理口+部署核对文档 | 配置真关闭；HTTPS 启用待部署（不部署） |
  | M-8 | PG 索引缺失 | 索引+幂等迁移+embedded PG | 真关闭 |
  | M-9 | 过期状态用户不可见 | me 权益/订单 expired 可见测试 | 真关闭 |
  | M-10 | 无结构化日志/metrics | JSON 日志+/metrics 管理员鉴权 | 真关闭（计数进程内登记） |
  | L-6 | 健康端点信息泄露（登记定义） | /health 只回 status/db/redis 布尔，不回版本/密钥（既有+复核） | 真关闭 |
  | L-9 | 列表接口分页不全（登记定义） | 审计列表补 offset、limit 上限既有 | 真关闭 |
  | L-10 | 导出无行数上限（登记定义） | 对账导出 limit 10000+公式注入防护既有 | 真关闭 |
  | L-11 | 前端轮询无退避（登记定义） | 登记：paid 轮询为有界定时器，失败退避留前端批次，不宣称关闭 | 登记 open |
  | L-13 | 日志含敏感标识（登记定义） | 结构化日志只记 method/path/status；审计脱敏 L-7 既有 | 真关闭（已列路径） |
  | L-14 余 | 备份 CI 断言余项 | 热修已关闭真跑/恢复；H3 复核资产断言 | 真关闭（复核） |
  | L-15 | .env.example 与配置不一致（登记定义） | iss/aud/dead-letter 占位同步+注释 | 真关闭 |
  | L-16 | 运维工具缺失（登记定义） | scripts/audit_uids.py+uid_audit 接口 | 真关闭 |
  | nonce 多副本 | 单进程 nonce 缓存 | DB 共享唯一约束+降级登记测试 | 真关闭（降级口径登记） |
  | iss/aud | 实际值未填 | 占位+部署核对步骤，待原生确认 | 登记 open（不编造） |
  | canonical 存量 | 存量 uid 未核对 | 核对工具/接口+迁移提醒 | 真关闭（工具）；实际核对部署时执行 |
  | lease 幂等 | 同 lease_id 重复 acquire 重置 meta | Lua 幂等分支+FakeRedis 镜像测试 | 真关闭 |

- **批H3 exit criteria**：
  - [x] 履约 CAS 并发只发一次（SQLite+embedded PG）
  - [x] 管理员写+审计同事务，审计失败回滚
  - [x] 读路径 recompute 并发安全；queued 直接过期留痕
  - [x] debt 抵扣/豁免并发 CAS
  - [x] 迟到二次 trade_no 拒绝审计
  - [x] M-3 同步阻塞移出事件循环（已列路径）
  - [x] M-4 死信重放幂等+终释放+审计
  - [x] M-5 Caddy 安全头/体上限/来源限制+HTTPS 部署核对（未部署）
  - [x] M-8 索引迁移幂等+embedded PG 实跑
  - [x] M-9 过期可见；M-10 结构化日志+/metrics
  - [x] L-6/9/10/13/14余/15/16 关闭，L-11 登记 open
  - [x] nonce DB 共享存储+降级登记；iss/aud 占位核对步骤（实际值待原生）
  - [x] canonical 存量核对工具；同 lease_id 重复 acquire 幂等不重置 meta
  - [x] 全量测试通过（含 embedded PG）
  - [ ] CI 以最新 head 绿
  - [ ] 小江审核通过后由小光验收合并
- **迁移/回滚/备份（H3 增量）**：新增 `internal_nonces` 表与查询索引，迁移幂等纯增量；回滚恢复备份或切回上一版（旧代码忽略新表/索引，nonce 回单进程口径）。死信 sidecar 状态文件随死信卷备份。


### 功能倍率（批2）

- 守卫路径→功能映射（sitecustomize `FEATURE_PATH_MAP`，回归测试锁定）：
  `/api/chat`、`/api/v1/chat`、`/ws`、`/api/ws`→`chat`（WS 通用通道登记
  chat）；`/api/solve`→`solve`；`/api/research`→`research`；
  `/api/question`→`question`。功能标签经签名身份头 v2 传递（进 HMAC
  防伪），LiteLLM 签名 metadata 透传到扣费；body 标签与签名不一致拒绝。
- 计费 = 模型倍率 × 功能倍率，起始全 **1.0**；最低消费（weighted
  tokens）仅 `research=100`、`question=50` 小额，其余 0。均可调：
  `FEATURE_MULTIPLIERS_JSON` / `FEATURE_MIN_TOKENS_JSON`（JSON 覆盖已登记
  功能，见 `.env.example`），改后重启生效并生成新 `pricing_version`
  （快照含功能倍率/最低消费，历史账本不改）。
- 未登记功能 **fail-closed**（check/deduct 400，不按 1.0 静默通过）；
  标签缺失（旧调用方/存量死信）按 `chat` 登记口径。账本记录
  `feature`/`feature_multiplier`/`min_charge_applied` 快照，历史行 NULL
  不伪造；迁移幂等补列，回滚=回退代码（新列保留无害）。
- **观察一周**（不部署口径下先行文档化，部署后执行）：每日查
  `GET /api/admin/feature_usage?days=7`，看按功能调用量、weighted
  占比、最低消费命中率、单次均值；一周后评估：research/question
  命中率过高（>30%）说明最低消费偏高或短调用多，先降最低消费再谈倍率；
  某功能 weighted 占比与调用占比显著背离再小步调倍率（单次 ±0.25 内），
  调整走 env+新 pricing_version，调整前后各留一周数据对照，不回改历史。

### 用量统计（批3，P0-3）

- 接口 `GET /api/admin/usage_stats`（管理员鉴权 `X-Admin-Key` + 真实 IP
  白名单）：按**模型/功能/用户/时间**聚合账本 `entry_type='usage'` 行，
  返回 `totals`（调用量、total/weighted、prompt/completion、最低消费
  命中、distinct 用户）与 `by_model`/`by_feature`/`by_user`（Top N）/
  `by_time`，每桶含调用量、weighted 消耗、weighted/calls 占比、单次
  均值、最低消费命中率；各维度 weighted 合计与 totals 对账一致
  （by_user 受 Top N 截断时除外）。
- 参数：`days` 1–90（默认 7）、`granularity=day|week`（UTC 日桶 / ISO
  周桶，周一为桶首）、`top_users` 1–100（默认 20），可按 `user_id`/
  `model`/`feature` 筛选；越界由 Query 校验拒绝（422）。Postgres 日桶
  用 `date(timezone('UTC', created_at))`，不随会话时区错位（embedded
  PG 非 UTC 会话时区边界测试覆盖）；SQLite 存 naive UTC 直接取日。
- 功能维度用批2 `feature` 快照列，历史 NULL/空归 `legacy` 桶
  （`feature=legacy` 可单独筛），不伪造；退款冲销/debt 等非 usage 行
  不计入调用量。聚合走 SQL GROUP BY，复用
  `ix_token_ledger_entry_created`/`ix_token_ledger_user_created` 并新增
  复合索引 `ix_token_ledger_entry_model_created`/
  `ix_token_ledger_entry_feature_created`（迁移幂等纯增量，回滚=回退
  代码，索引保留无害；无新表无回填）。
- 管理员页面 `GET /admin/usage`（静态壳无数据）：页面内填 Admin Key
  后请求上述接口渲染四维表，密钥只存页面内存不落 storage。脚本外置
  为 `GET /admin/usage.js` 同源静态路由（页面 CSP `script-src 'self'`
  无 `unsafe-inline`，内联脚本会被拦截，不放宽 CSP）；Caddy 对
  公网面 Caddy 对 `/admin/usage`、`/admin/usage.js` 与
  `/api/admin/*` 无条件 403（不按来源 IP 放行，隧道后源 IP
  可能恒为网桥网关）；管理访问只走 18081 管理面
  （`caddy/Caddyfile.admin`，SSH 隧道）。批2 `feature_usage` 观察
  接口保留不变。

  | 编号 | 项 | 实现 | 状态 |
  |------|----|------|------|
  | P0-3 | 用量统计看板 | usage_stats 聚合 API + /admin/usage 页 | 真关闭（待审核合并） |
  | 批3-模型 | 按模型聚合 | by_model + 复合索引 | 真关闭 |
  | 批3-功能 | TokenLedger 功能维度 | by_feature，NULL→legacy | 真关闭 |
  | 批3-用户 | 按用户聚合 | by_user Top N + distinct_users | 真关闭 |
  | 批3-时间 | 时间桶日/周 | by_time UTC 日/ISO 周 | 真关闭 |

- **批3 exit criteria**：
  - [x] 管理员可按模型/功能/用户/时间筛选查看，统计数与账本对得上
  - [x] 调用量/weighted/占比/时间桶（日/周）齐备，legacy 不伪造
  - [x] 参数校验（days/粒度/Top N 上限）+ 管理员鉴权
  - [x] 索引复用+复合索引迁移幂等，无新表无回填
  - [x] 管理员页面挂载（静态壳+鉴权接口，密钥不落 storage）
  - [x] 全量测试通过
  - [ ] CI 以最新 head 绿
  - [ ] 小江审核通过后由小光验收合并

### 服务器临时修复入仓（批N0）

- **机构版口径（服务器实测）**：DeepTutor 机构/多用户版已开启（`data/system/auth/auth.json` 中 `enabled=true`，中文 UI 默认），原生 JWT 由机构版签发；`DEEPTUTOR_JWT_SECRET` 必须与 DeepTutor `data/system/auth/auth_secret` 同步（只存服务器 `.env` 600，不进仓不经聊天，轮换须两侧同改并重启 billing+overlay）。
- **身份契约**：登录 Cookie 为 `dt_token`（billing 与 overlay 名单首位，旧 `pb_auth` 等兼容保留）；canonical uid claim 为 `uid`（`DEEPTUTOR_JWT_UID_CLAIM` 默认 `uid`，两侧一致）；机构版 JWT 无 `iss`/`aud`，`DEEPTUTOR_JWT_ISSUER/AUDIENCE` 保持为空=不校验，**不宣称已校验 iss/aud**，将来上游签发带 iss/aud 再填值启用精确匹配。
- **悬浮球**：右上定位 `top:76px`（避开原生顶栏），右下旧定位废止。
- **compose/Dockerfile**：修复 environment 列表内注释行 bug（`- # ...` 会生成空环境项）；billing Dockerfile 支持可选 `PIP_INDEX_URL` build-arg（国内 PyPI 镜像，默认官方源）。
- **N1 开关默认关**：`REGISTRATION_ENABLED=false`（compose/.env.example 默认）；真实支付保持 `PAYMENT_PROVIDER=disabled` 不变。

### 自助注册 + 注册赠送（批N1，邀请制）

- **口径**：D1 保留 Access 邀请制先行，本层再叠邀请码（`REGISTRATION_INVITE_CODES`，只存服务器 `.env`）；D2 赠送 `SIGNUP_BONUS_TOKENS`（默认 50,000）+ `SIGNUP_BONUS_EXPIRE_DAYS=30` 天过期 + 邮箱验证后发放；D3 自建图形验证码（点阵像素 SVG、无明文字符，一次性、5 分钟）+ IP/邮箱限流（`POST /api/register` 与 captcha/verify 同属 register 限流组 10 次/60 秒/IP）。
- **开关默认关、开启 fail-closed + 真实 IP 硬门槛**：`REGISTRATION_ENABLED=true` 须同时配齐邀请码、`DEEPTUTOR_INTERNAL_URL`+`DEEPTUTOR_ADMIN_TOKEN`（上游建号管理员服务账号，只存服务器 `.env` 600）、`SMTP_HOST`/`SMTP_FROM`（邮箱验证），且真实 IP 信任链已按 PREDEPLOY 5.2 判定+伪造头 5 项实测全过存档后设 `REGISTRATION_REAL_IP_VERIFIED=true`；缺任一启动拒绝，**真实 IP 未闭环不得以降级口径开启注册**。上游建号/查号契约（`POST/GET /api/auth/users`，Bearer 管理员令牌）**开启前须在服务器实测核对**，未核对不得开启。
- **流程**：验证码+邀请码+限流 → 预登记 `creating` 记录 → 上游建号（密码不落库不记审计；首次上游已存在 409 标 `failed` 不发赠送防冒领；建号结果不明保持 `creating` 可重试续跑绑定，查不到 uid 置 `orphan` 人工对账，不留无主孤儿）→ 验证邮件（24h 链接、token 只存哈希）→ 验证后赠送走 entitlement 事件（`signup_bonus`，带过期）+ token ledger 入账；注册开启时建档不预发赠送防双发。邮箱幂等：重复注册 409、未验证重发验证邮件。Caddy 显式路由 `/api/register`+`/api/register/*` 到 billing（排在 `/api/*` 上游通配之前）。
- **赠送池与 kill switch**：`SIGNUP_BONUS_DAILY_CAP_TOKENS`（默认 250 万/日）+ `SIGNUP_BONUS_TOTAL_CAP_TOKENS`（默认/硬上限 500 万，配置超过或设 0 启动拒绝），池子校验与入账在控制行锁内原子完成（防并发超发/双发，锁竞争 503 可重试）；超限 `bonus_pending`，管理员 `POST /api/admin/registration/bonus/retry` 补发。kill switch 三路：`REGISTRATION_KILL_SWITCH=true`、管理员 `POST /api/admin/registration/kill`、`REGISTRATION_MAX_PER_HOUR`（默认 100）单小时超量自动触发（审计留痕，人工解除）；**kill switch/注册关闭期间 verify 停发且不消费 token、bonus_pending 补偿同步禁用（503）**，解除后原链接/补发恢复。
- **过期回收（分账）**：赠送到期 lazy 回收，usage 按 FIFO 先扣最早到期赠送桶，只扣赠送桶到期剩余且不超过余额——已消耗不追扣、付费买入额度不误扣，ledger `signup_bonus_expire` 留痕。
- **真实 IP 未闭环=注册硬门槛未过**：2026-12-28 实测全 `172.22.0.1` 未修复（见 PREDEPLOY 5.2），`REGISTRATION_REAL_IP_VERIFIED` 保持 `false`，注册不得开启；修复+伪造头实测存档后才可设 `true`。不放宽信任凑合。
- **N1 exit criteria**：
  - [x] 开关默认关 503；开启配置不全启动拒绝（邀请码/上游/SMTP）
  - [x] 邀请码/验证码/邮箱限流/邮箱幂等/上游已存在不发赠送
  - [x] 邮箱验证后赠送走 entitlement+ledger 带 30 天过期、过期回收未用
  - [x] 赠送池原子发放+总盘 500 万硬上限；kill switch env/管理员/自动三路，verify 不消费 token、pending 补偿同步禁用
  - [x] POST /api/register 限流、验证码点阵非明文、Caddy /api/register* 路由 billing、过期 FIFO 分账
  - [x] 真实 IP 硬门槛：未验证开启注册启动拒绝（实测全 172.22.0.1 未闭环，PREDEPLOY 5.2）
  - [x] 全量测试通过
  - [ ] CI 以最新 head 绿
  - [ ] 小江审核通过后由小光验收合并；开启注册前上游建号契约服务器实测
### 存储分档（批N2，知识库配额）

- **配额（D4）**：free 100MB / pro 1GB / max 5GB（MiB，`STORAGE_QUOTA_FREE/PRO/MAX_MB` 可调、须单调递增启动校验），文件数上限 200/2000/10000 并设。核算按知识库目录实际占用（含向量索引），compose 将 deeptutor 数据卷只读挂到 billing `/deeptutor-data`（`STORAGE_SCAN_ROOT`）扫描 `<root>/<user_id>/`；无扫描根时以管理员 `POST /api/admin/storage/report` 上报为准，`POST /api/admin/storage/scan` 触发全量扫描，`GET /api/admin/storage` 看总闸与超限名单，均审计。用户口径 `GET /api/vip/storage`。
- **服务端强制**：overlay 守卫知识库写路径（`STORAGE_GUARD_PATHS` 默认 `/api/knowledge,/api/kb,/api/v1/knowledge,/api/v1/kb`，POST/PUT/PATCH），写前调 billing `POST /internal/storage/check`（签名身份）预检当前用量+本次 `Content-Length`+文件数+磁盘总闸+embedding 预估，拒绝回 507；billing 不可达 fail-closed 拒绝新增，GET/DELETE 不经守卫（存量可读可删）。**上游实际知识库路由须在服务器实测核对后调整 `STORAGE_GUARD_PATHS`，未核对不宣称全覆盖**；chunked 无 Content-Length / 声明长度造假时按 billing `reservation_bytes` 预留上限（配额余量∩embedding 余额）流式计数、超顶中止（小江 N2 必改）；入口覆盖清单见 [docs/STORAGE-ENTRYPOINTS.md](docs/STORAGE-ENTRYPOINTS.md)，待实测项未核对不宣称覆盖。
- **超限冻结不删 + 宽限 30 天**：用量超档位配额即冻结新增/扩容，存量保留、**永不自动删数据**；首次检出超限记 `over_since`，宽限 `STORAGE_GRACE_DAYS=30` 天为保留期，宽限后仍不自动删（管理员删除须审计，本批无自动删除路径）；删除存量或升级后自动解冻。降档/到期归一 free 后超限同口径。
- **磁盘总闸 80%**：扫描根所在盘使用率 >= `STORAGE_DISK_GATE_PERCENT=80` 时暂停一切新增上传与新注册（存量可读可删），防盘满拖垮 SQLite；恢复低于阈值自动放行。
- **embedding 计入（D5）**：向量索引占用计入存储用量；向量化 token 计入额度扣减（真向量化打标：出站 `/embeddings` 端点 / LiteLLM `call_type=embedding` 才标 `feature=embedding`，知识库写请求内 chat 调用不误标；倍率 1.0 起、功能倍率可配，上游向量模型名原样入账，其余功能未登记模型仍 fail-closed）；上传前按 `incoming_bytes/STORAGE_EMBEDDING_BYTES_PER_TOKEN`（默认 /4）预估，余额不足拒绝新增。
- **N2 exit criteria**：
  - [x] 三档配额/文件数/宽限/总闸配置化+启动校验（单调递增）
  - [x] 目录实际占用扫描核算（含索引、符号链接不跟随、防目录穿越）+ 管理员扫描/上报/总览审计
  - [x] 写前服务端预检（overlay 守卫+billing 判定，fail-closed，读/删放行）
  - [x] 超限冻结不删断言、宽限 30 天、删除后解冻
  - [x] 磁盘 80% 总闸暂停新增+新注册
  - [x] embedding 索引占用+token 扣减+预估余额门槛
  - [x] 小江必改 4 项：预留流式中止、核算零值不覆盖、embedding 真向量化打标、入口覆盖清单入仓（docs/STORAGE-ENTRYPOINTS.md）
  - [x] 全量测试通过
  - [ ] CI 以最新 head 绿
  - [ ] 小江审核通过后由小光验收合并；上游知识库路由服务器实测核对 `STORAGE_GUARD_PATHS`
- **真实 IP 信任链（先测后定、不放宽）**：公网 Caddy 只信回环的 `CF-Connecting-IP`，cloudflared 经宿主机端口入容器时源 IP 可能为 Docker 网桥网关，2026-12-28 服务器实测 `remote_ip`/`client_ip` 全为 `172.22.0.1`（Docker 网桥网关），真实 IP 未被采信、审计/限流失真，**未修复、未闭环，不宣称真实 IP 已通**。判定与处置见 [docs/PREDEPLOY.md](docs/PREDEPLOY.md) 5.2：先看 Caddy access log `remote_ip`/`client_ip` 实测，修复二选一（只信网关 /32，或 cloudflared 入 dtnet 直连公网 Caddy）经小江审，禁止放宽到 `private_ranges`/RFC1918/`/24`。

### 管理配置页（批N3，仅 18081）

- **范围**：供应商/模型/key、tutor-fast/tutor-pro 映射、价格倍率、测试连接，页面 `/admin/config`、接口 `/api/admin/config*`，详见 [docs/ADMIN-CONFIG.md](docs/ADMIN-CONFIG.md)。仅 18081 管理面（SSH 隧道）访问，公网 Caddy 对 `/admin/config*` 与 `/api/admin/*` 一律 403，接口层再验 Admin Key+来源白名单，写操作须 CSRF token。
- **key 只写**：永不回显明文/尾 4/指纹，只回 `key_set`/`needs_refill` 与更新时间；DB 只存密文（AAD 绑供应商+api_base origin，**host 变更须重填**、旧 key 不带到新主机），主密钥 `ADMIN_CONFIG_MASTER_KEY`（>=32 字符）只经服务器 `.env` 注入、与 DB 分离并单独备份，丢失/轮换须手工重填各供应商 key（未重填保存被挡）；未配主密钥接口 503、占位/弱值启动拒绝。审计脱敏，不记 key 任何片段。
- **映射与热重载降级**：保存生成 LiteLLM config 原子替换（文件 0600/目录 0700，含明文 key 供 LiteLLM 读）；清空 key 删除生成明文，无生成标记的在用配置不覆盖不删除；配了 `ADMIN_CONFIG_RELOAD_URL` 且调用成功才算热重载，失败回滚旧文件并校验回滚 reload、不落库；**未配 reload 端点只生成、待重启 LiteLLM 生效，不宣称热重载**。倍率与配置同事务生成新 `pricing_version`、DB commit 后才应用到进程（只 update 无空窗，commit 失败不生效），历史快照不变，敞口超限拒绝；PUT 全程进程锁串行+版本冲突 CAS rowcount 校验回 409，并发一成一 409、文件 DB 一致。reload 只发内网端点且不跟随重定向（master key 不外带）。
- **测试连接 SSRF**：仅 https（内网 http/私网须 `ADMIN_CONFIG_TEST_ALLOW_HOSTS` allowlist），端口白名单 `ADMIN_CONFIG_ALLOWED_PORTS`（默认仅 443），api_base/key 拒 CRLF/控制字符，保存即拒私网/元数据/非规范数字 IP 主机（allowlist 内网供应商除外），DNS 解析逐 IP 验公网单播（含转换内嵌私网）、连接钉 IP 防 rebinding，不跟随重定向、超时/响应上限，不回显 key；已存 key 只发往绑定 host。启用前 18081 实测与备份口径见 docs/ADMIN-CONFIG.md，未实测不启用。
- **补项 call_type 注入**：embedding 打标只信 LiteLLM 框架 `call_type` 参数，请求体里的 `call_type` 是客户端可控字段，注入 `call_type=embedding` 不得冒领向量化功能标签，pre-call 钩子剥除该字段。
- **N3 exit criteria**：
  - [x] 18081 隔离口径+Caddy 公网 403+Admin Key/来源白名单+CSRF 矩阵
  - [x] key 只写不回显（无尾 4/指纹）、密文落库、主密钥分离/备份/轮换文档
  - [x] 原子替换+reload 失败回滚不落库；未配 reload 如实降级待重启
  - [x] 倍率新 pricing_version+敞口守卫+版本冲突 409
  - [x] 测试连接 SSRF（私网/rebinding/http 拒绝、钉 IP）
  - [x] call_type 注入修复（只信框架参数、剥除请求体字段）
  - [x] 小江 7 必修：key 绑 host 变更须重填、CAS rowcount、回滚 reload 校验、清空删明文+目录 0700、SSRF 端口白名单拒 CRLF、公网 18080 无条件拦 admin（18081 管理面单独 Caddyfile）、主密钥轮换手工重填
  - [x] 全量测试通过
  - [ ] CI 以最新 head 绿
  - [ ] 小江审核通过后由小光验收合并；reload 端点契约服务器实测

## 支付关闭模式（PAYMENT_PROVIDER=disabled）

部署第一层（切流量、不含真实支付）口径，真实支付开启须第二次独立确认（见 [docs/PREDEPLOY.md](docs/PREDEPLOY.md) 第 6 项）：

- **守卫**：`disabled` 时双渠道商户参数可留空（服务器不放未启用渠道的假密钥；compose 渠道变量亦为可选），但双渠道仍查占位/弱值：`EPAY_KEY`/`XUNHU_APPID`/`XUNHU_APPSECRET`/`EPAY_API_URL`/`EPAY_PID` 留有 `your-*`/`pay.example.com` 等公开占位值或弱密钥即启动拒绝，验签亦恒 `False`（公开占位密钥可被任何人用来伪造已验签回调）；通用密钥（INTERNAL/ADMIN/JWT/LITELLM/UPSTREAM）仍全查。`ALLOW_MOCK_PAYMENTS` 必须 `false`，`PUBLIC_BASE_URL` 必须公网 http(s)（非 localhost），否则启动拒绝。**disabled 写死仅限从未启用真实支付的部署**：启动时查库，已有 `epay`/`xunhu` 真实渠道订单即拒绝启动；真实支付开启后**禁止切 `disabled` 关停**（亦禁止切 `mock`），关停只能二选一——方案 A `PAYMENTS_ENABLED` kill switch（当前代码尚无此开关，须在开启真实支付前实现：create/resume 503+审计、notify 验签照常履约/入迟到队列；未实现不得宣称一键关停）或方案 B Caddy 封 `/api/pay/create`+`/api/pay/resume` 503 保留 `/api/pay/notify/*`，provider 保持 `epay`/`xunhu` 与真实商户参数不变。
- **接口**：`POST /api/pay/create`、`/api/pay/resume` 一律 503「充值暂未开放」+ 审计 `pay.disabled_rejected`，不建单、不生成支付链接。真实渠道回调 `/api/pay/notify/{epay,xunhu}` **不得一刀切拒绝**：验签/时间窗/商户号/金额校验照常，伪造或无密钥无法验签的回调 400 `fail`+审计 `pay.callback_rejected reason=bad_signature`；已验签成功回调不自动履约，关闭订单后入迟到付款队列（审计 `pay.late_payment_queued reason=payments_disabled`）并回 `success` 止网关重试，人工对账处置（24h 目标），重放幂等不双入队。notify 防刷：body/query 上限 `PAYMENT_CALLBACK_MAX_BODY_BYTES`（默认 16384，超限 413）、应用层限流 notify 组 300 次/60 秒/IP（隧道后源 IP 恒定时为全局额度，真实网关重试量须预留）、未验签拒绝审计（`bad_signature`/时间窗/`body_too_large`）按 (provider, reason) 采样落库（每 60 秒最多 10 条，超出计数、下一条带 `suppressed=N`），防伪造回调刷爆 `audit_logs`；已验签路径审计不采样。mock 非真实渠道，收银台与回调均 404。`/api/vip/me` 等非支付接口不受影响。Caddy 封下单片段（回滚方案 B）可叠加保留，双保险，但**不得封 notify**。
- **阶段 B 访问形态（明文禁登录/管理）**：无备案非标明文端口（如服务器 8080 已占用改 `HTTP_PORT=18080`）只作容器映射/健康与隧道落点，**禁止经明文 HTTP 登录或管理**（口令/JWT/Admin Key 明文传输），安全组不得把 18080 对公网开放。登录/管理二选一：① SSH 隧道 `ssh -L 18080:127.0.0.1:18080 <server>` 后浏览器开 `http://localhost:18080`（仅管理员/有 SSH 账号的白名单）；② 8443 TLS（`HTTPS_PORT=8443`，证书须 DNS-01 签发或外部签发挂载，现 `caddy:2-alpine` 无 DNS 插件、HTTP-01/TLS-ALPN 在无备案 80/443 不通时走不通，不得宣称改端口即有 HTTPS），白名单用户经 `https://域名:8443` 登录。管理接口/页仍仅内网/隧道来源。
- **启用真实支付四步缺一不可**：①第二次独立确认；②`PAYMENT_PROVIDER` 改 `epay`/`xunhu` 并填真实商户参数（守卫恢复双渠道全查）；③摘除 Caddy 封下单片段（如有）；④沙箱全链+小流量观察。禁止切回 `mock` 关停（守卫拒绝）。

- **disabled exit criteria**：
  - [x] 守卫：disabled 无渠道密钥放行、双渠道占位/弱密钥启动拒绝且验签恒 False、mock 开关/本机 URL 拒绝、epay/xunhu 双渠道全查不回退
  - [x] disabled 仅从未启用真实支付可用：库中已有 epay/xunhu 订单启动拒绝（开启后只能 A/B 关停）
  - [x] notify body 上限 413 + 未验签拒绝审计采样（suppressed 汇总）防刷爆
  - [x] create/resume 503+审计、不建单（ASGI）
  - [x] notify epay/xunhu 验签后入迟到队列不履约、重放幂等、伪造验签失败拒绝+审计、mock 404（ASGI）
  - [x] 注册赠送 `SIGNUP_BONUS_TOKENS=0` 实测可关闭（新建档余额 0、已建档不追溯、负数守卫拒绝）
  - [x] SQLite 单 worker 写死（Dockerfile+compose `--workers 1`）、WAL+busy_timeout 在位（部署资产断言）
  - [x] `/api/vip/me` 正常、mock 收银台 404
  - [x] 全量测试通过
  - [ ] CI 以最新 head 绿
  - [ ] 小江审核通过后由小光验收合并

## 镜像锁定、健康检查与运维

### 镜像 digest 锁定

所有镜像都用 `tag@sha256:<digest>` 固定（`docker compose` 与 `billing-service/Dockerfile`、`deeptutor-overlay/Dockerfile` 默认值一致），升级必须显式改 digest 并跑完 `pytest` 回归，避免上游 `latest`/`main-latest` 漂移导致回调签名或基础镜像变化：

| 服务 | 锁定内容 |
|------|----------|
| `caddy` | `caddy:2-alpine@sha256:003a9780…636f0` |
| `frontend-injector` | `nginx:alpine@sha256:25a0ee12…c2c8` |
| `redis` | `redis:7-alpine@sha256:7f7d30b7…7fbe` |
| `litellm` | `ghcr.io/berriai/litellm:main-latest@sha256:19f8eb4a…dd60` |
| `deeptutor` | `DEEPTUTOR_IMAGE_TAG=1.7.7@sha256:288c5a73…f594`（`.env` 可覆盖，格式 `tag@sha256:...`） |
| `billing-service` | `FROM python:3.12-slim@sha256:5b5fe805…5016` |

升级流程：查询新版本 digest → 同步更新 `docker-compose.yml` / `Dockerfile` / `.env.example` → `python -m pytest -q` → 路由器/宿主机 `docker compose up -d --build` → 核对 `docker ps` 全部 `healthy` 与 `/health` 返回。

### 健康检查与启动顺序

- `billing-service` 新增 `GET /health`（返回 `{"status":"ok|error","db":true|false,"redis":true|false}`，DB/Redis 任一异常返回 503；不返回任何密钥），`Dockerfile` 与 compose 均配置 `HEALTHCHECK`。
- 6 个服务全部配置 healthcheck：`caddy` / `frontend-injector` 用 BusyBox `wget` 探测首页；`redis` 用 `redis-cli ping`；`litellm` 探测 `/health/liveliness`；`deeptutor` 沿用镜像自带 `/app/healthcheck.py`。
- `depends_on` 全部改为 `condition: service_healthy`：`redis → billing-service → litellm / deeptutor → frontend-injector → caddy`，避免冷启动窗口把 502 暴露给用户。
- Redis 以 `--appendonly yes --maxmemory 128mb --maxmemory-policy noeviction` 启动（AOF 持久化 + 内存上限）；Redis 端口不对外发布，仅容器网络内可达。

### 数据库与 PostgreSQL

- 默认 `DATABASE_URL=sqlite:////data/billing.db`；SQLite 形态 **billing 单 worker/单副本写死**（Dockerfile 与 compose 均 `--workers 1`，不得 `--scale billing-service>1`），连接启用 WAL+`busy_timeout=30000`+`synchronous=NORMAL`；备份恢复演练上线前必做（见下），扩容先切 PostgreSQL 并过死锁门槛；依赖已在 `requirements.lock` 中锁定。
- 需要 PostgreSQL 时设置 `DATABASE_URL=postgresql://user:password@host:5432/billing` 即可，镜像已包含 `psycopg2-binary`；`init_db()` 的 `create_all` 会建表并创建 `(user_id, request_id)` 唯一索引（无需手工迁移）。

### 备份、恢复与回滚

- 备份脚本：`scripts/backup.sh` 用 SQLite 在线备份 API 生成一致性 `billing.db` 快照（单独 append 进归档，不与 `--exclude` 同一次 tar，避免快照被误杀，审计 C-1），并把 `DATA_ROOT` 下 billing/redis/deeptutor/caddy 数据打包到 `backups/deeptutor-quota-backup-<时间戳>.tar.gz`，默认保留 14 天。`umask 077`，`BACKUP_DIR` 权限 700、归档 600；结尾自检归档内含 `billing/billing.db` 且解出大小 > 0，否则删半成品并失败退出。`billing/billing.db` 缺失时默认失败（防 `DATA_ROOT` 指错产出无账本的“成功备份”）；PostgreSQL 部署确无 SQLite 文件时显式 `BACKUP_ALLOW_MISSING_BILLING_DB=1` 跳过并警告，账本须另行 `pg_dump`：
  ```sh
  DATA_ROOT=/data/deeptutor-quota-test/data BACKUP_DIR=/data/deeptutor-quota-test/backups sh scripts/backup.sh
  tar -tzf backups/deeptutor-quota-backup-<时间戳>.tar.gz | grep billing/billing.db
  ```
- 恢复：`docker compose -p <项目名> down` → 将备份包解压覆盖 `DATA_ROOT`（`tar -xzf backups/xxx.tar.gz -C "$DATA_ROOT"`）→ `docker compose -p <项目名> up -d`。
- 恢复演练（上线前与每次备份策略变更后各做一次）：解归档到临时目录 → `sqlite3 <临时目录>/billing/billing.db "PRAGMA integrity_check;"` 应为 `ok` → 抽查订单/账本行数与线上量级一致 → 记录演练日期与归档名。经 pytest（`tests/test_backup_hotfix.py`，CI 中运行）真跑备份+恢复断言（L-14）。
- 升级回滚：记录当前 `.env` 的镜像 digest 与 `docker-compose.yml` 提交哈希；出问题时切回上一版 digest，`docker compose up -d --build` 即可回滚（数据库 schema 变更从 `create_all` 出发，建议升级前先执行一次 `scripts/backup.sh`）。
- 审计热修 exit criteria（C-1/H-3/L-14/H-6 骨架）：
  - [x] `tar -tzf` 归档含 `billing/billing.db`，结尾自检大小 > 0，失败删半成品
  - [x] 备份权限：`umask 077`、归档 600、`BACKUP_DIR` 700
  - [x] CI 真跑 backup 断言 + 恢复演练（integrity_check/行数据）
  - [x] 默认配置无法对外收 mock：`.env.example` 默认 `ALLOW_MOCK_PAYMENTS=false` + `SITE_ADDRESS=localhost`，公网可达+mock 启动拒绝
  - [x] mock 回调一次性 HMAC token（绑定订单+金额，无签名/重放拒绝）
  - [x] 支付接口 ASGI 层测试骨架先行（H-6，H2 扩全量）
- 审计其余分诊备案（只登记，随对应批次关闭）：H-5/H-6 全量与 `create_order` 异常透出、回调 body 大小上限、CSRF 防护三项已随批H2 关闭（见「身份/租约硬化（批H2）」）；M-4 死信挂卷已随批H1 落地（持久卷+启动可写校验），重放仍 open 留批H3；其余 H1/H2/H3 并入项见 ROADMAP 定版顺序。
- 密钥轮换：更新 `.env` 中对应密钥后重建 `billing-service` / `deeptutor` / `litellm`；`DEEPTUTOR_JWT_SECRET` 必须始终与 DeepTutor 原生签发密钥一致。

## 自动化测试与 CI

本地运行（Hermetic 测试，不依赖真实 Redis / 网关 / Docker，使用内置测试桩）：

```bash
pip install -r billing-service/requirements.lock pytest
pytest -q
```

`requirements.txt` 保留带上下界的兼容范围，`requirements.lock` 为 Linux/Python 3.12 精确锁定版本；Docker 构建与 CI 均使用 `requirements.lock`。

测试覆盖（`tests/`）：

- `test_identity.py`：JWT 验签/篡改/算法/过期、内部签名身份头、伪造 Header/query/Cookie 拒绝、`/api/vip/me` 未认证最小响应、`/api/pay/create` 身份校验、`/vip` 调试框移除
- `test_config_guard.py`：占位/空/短密钥拒绝、provider 规则、mock 隔离、`verify_internal`/`verify_admin` fail-close、管理员 CIDR、compose `:?` 守卫与 Caddy 内网限制
- `test_ledger.py`：余额原子扣减与下限钳制、`request_id` 顺序/并发幂等、唯一索引、并发履约只发卡一次
- `test_lease.py`：ZSET 租约并发上限、过期清理、归属校验释放与续期、`/internal/check|deduct|release_slot|refresh_slot`
- `test_payment_callbacks.py`：易支付/虎皮椒/模拟支付回调验签、金额/商户号/通道绑定、已支付订单篡改拒绝、GET/POST 与响应体口径
- `test_stream_retry.py`：流式缺 usage 估算、多来源 usage 提取、扣费失败重试/死信、lease 透传
- `test_health.py`：`/health` 正常返回 200、Redis 异常返回 503、`quota_engine.ping`
- `test_membership.py`：SKU 定价不倒挂、可交付模型与 LiteLLM 配置一致、模型权限与未知模型 fail-closed、续费/升级/低等级购买/到期归一状态机、管理员显式 `grant_tokens`（重复 set_tier 不重复发额度）与 UTC 时间序列化
- `test_orders.py`：订单 `expire_at` 与超时关闭、续付归属/状态校验、退款 Token 回收（下限 0）与等级重算/状态/审计、管理员订单列表过滤、对账汇总与 CSV 导出（含公式注入防护）、审计列表、轻量摘要接口
- `test_h1_payment_hardening.py`：resume 通道切换拒绝审计、回调计数/实付快照/重放、trade_no 冲突与迁移去重、迟到付款入队→人工履约/退款标记→overdue、建单幂等键、legacy 退款确认与手工处置
- `test_postgres_h1.py`：Postgres 真组件（需 `DT_PG_TEST_URL`，CI 未配置跳过）：迁移幂等、唯一索引、迟到队列、履约/退款
- `test_batch1_pricing_entitlement.py`：建单快照后调价履约仍按快照、账本版本/倍率快照、max 期间买 pro 排队接续、退款冲销等级回落（排队 pro/free/升级还原）、同档续费顺延、老库迁移幂等与 legacy 不伪造
- `test_security_http.py`：滑动窗口限速与 429/`Retry-After`、安全响应头/CSP/缓存策略中间件、Caddy 安全头与 `/vip` 精确路由、`vip.html`/`vip.js`/`vip.css`/`widget.js` 前端安全与可访问性资产约束、新路由注册与静态资源类型
- `test_deploy_assets.py`：overlay `.pth`、`DATA_ROOT` 绑定、可配置端口、镜像 digest 锁定、healthcheck 与 `service_healthy` 依赖、依赖锁文件与备份脚本
- `test_backup_hotfix.py`：backup.sh 真跑断言（归档含 billing.db、权限 600/700、WAL/SHM 不入档）、恢复演练（解归档 + integrity_check + 行数据）、billing 目录无 db 安全侧失败（C-1/L-14）
- `test_asgi_payment.py`：支付接口经 ASGI 层（H-6 骨架 + H1 核心路径：建单幂等、mock 回调、迟到入队、resume 通道拒绝）、mock 一次性 HMAC token（无签名/过期/重放/订单金额不匹配拒绝）、公网可达+mock 启动守卫与 `.env.example` 默认安全侧（H-3）
- `test_h2_identity_lease.py`：批H2 fail-closed/metadata 签名/租约续期/H-5 真实 IP/XFF 受信链/JWT exp·iss·aud/内部防重放/非 ASCII 头/金额格式/敞口公式/CSRF/body 上限/create_order 通用文案/ASGI 全权限矩阵（H-6）
- `test_dead_letter_poison_pill.py`：死信毒丸队首不阻塞、limit 先过滤后截取凑满、畸形 abandon、单条失败隔离
- `test_h3_concurrency_audit.py`：批H3 并发履约/审计同事务/读路径并发/queued 过期/debt CAS/迟到二次 trade_no/死信重放终释放/metrics/uid 核对/nonce 共享/租约幂等/索引资产
- `test_postgres_h3.py`：Postgres 真组件（需 DT_PG_TEST_URL）：M-8 索引、并发履约 CAS、nonce 唯一
- `test_h1_audit_items.py`：TTL 120/L-17、H-2 debt 记账抵扣豁免与迁移、M-6 回调时间窗、M-7 订单号熵、L-3 已退款回调止重试/缺金额流水号拒绝、金额格式、L-7 审计脱敏、L-12 配置报错、M-4 死信挂卷与可写校验

CI：`.github/workflows/ci.yml` 在 push / PR 到 `main` 时使用 Python 3.12 安装依赖、执行编译检查、`pytest -q`，backup 真跑断言经 pytest（`test_backup_hotfix.py`）执行，断言归档含 `billing.db`、权限 600 与恢复完整性（L-14）。
