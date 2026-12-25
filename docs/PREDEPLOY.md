# 部署前清单（PREDEPLOY）

> 适用：`25283531/deeptutor-quota-wrapper-v2` 首次部署 / 切流量 / 开真实支付前。
> 原则：逐项打勾、证据留存（命令输出/截图/日志存档到运维记录）、任一门槛未过不部署不开真实支付。
> 基线：main `8ab59d9`（批0→1→H1→H2→H3→2→3 + 两次热修全合并）。

## 1. 真实镜像冒烟（锁定 digest）

- [ ] 拉取锁定镜像并核对 digest：`docker pull ghcr.io/hkuds/deeptutor:1.7.7@sha256:288c5a731cfbeed951a5676101372ef076db789cd1858e1ced6e9b84086af594`，`docker images --digests` 与 compose/.env 一致。
- [ ] 沙箱起全栈（mock 支付 + mock 上游或沙箱 key，**不用假 key 冒充真实上游**：上游指向本地 mock 服务或渠道沙箱，`UPSTREAM_OPENAI_API_KEY` 只填沙箱 key）：`docker compose up -d`，各服务 healthcheck 全绿。
- [ ] billing 不可达 fail-closed 实测：沙箱内停 billing-service 后发起新的模型调用（chat/WS），须被拒绝（不放行、不扣费）；已开始的流式可完成，非模型页面不受影响；恢复 billing 后新调用恢复正常且账本无幽灵扣费。证据留存拒绝响应与账本查询。
- [ ] 原生登录：真实账号登录 DeepTutor，抓 JWT 解 payload，记录 claim 集合（uid claim 名、exp、iss、aud）与 Cookie 名（预期 `pb_auth`）。
- [ ] 守卫路径身份透传：`/api/chat`、`/api/solve`、`/api/research`、`/api/question`、WS 均带签名身份，未登录/伪造头被拒（fail-closed）。
- [ ] WS 功能路由核对：Caddy `handle /ws*` 直连 deeptutor:8001（不经注入层）；overlay `FEATURE_PATH_MAP` 中 `/ws` 与 `/api/ws` 均登记功能 `chat`（倍率 1.0）；WS token 仅 websocket scope 可用、过期 token 被拒。
- [ ] 逐功能实测账本标签（chat/solve/research/question 缺一不可）：在真实镜像里逐个功能各跑一轮（走各自真实入口：HTTP 守卫路径或 WS 内触发，以原生实际路由为准），每轮后查账本最新 usage 行，`feature` 须与该功能一致、`feature_multiplier`/`min_charge_applied` 快照正确（research 最低 100、question 最低 50 命中口径），不得落 `legacy`/`unknown`、不得串功能。**特别核对**：若 solve/research/question 实际经 WS 通用通道承载，标签将恒为 `chat`、其倍率与最低消费不生效——出现此情况须登记并部署前处置（改功能识别方式，或书面接受按 chat 计费），不得宣称已逐功能计费。证据：四功能各一轮的账本行（脱敏）与入口路径记录。
- [ ] 悬浮球注入：页面含 `/vip/widget.js`，点击打开会员页，`/api/vip/me` 返回正确 tier/余额。
- [ ] WS 连接：建立 WS 对话一轮，租约 acquire/refresh/release 正常，断开后槽位释放。
- [ ] 模型别名：`tutor-fast`/`tutor-pro` 经 LiteLLM 各调一次，账本落 usage 行（feature/model/multiplier 快照齐）。
- [ ] mock 支付全链：建单→收银台→回调→履约到账→重复回调不双发。
- 通过标准：以上全过，claim 集合与配置假设一致；不一致先改配置/代码并重跑契约测试，不得带病部署。
- 证据：digest 输出、JWT payload（脱敏）、各步截图/日志。
- 回滚：停沙箱栈即可，无生产影响。

## 2. PG 死锁复核（中级，部署前处置）

背景：embedded PG 连跑时 H3 并发履约用例出现 `DeadlockDetected` 并复现。
- [ ] 在 embedded/沙箱 PG 上连跑 H3 PG 并发：**20 轮 × 6 并发全绿**才关闭。
  命令示例：`for i in $(seq 1 20); do DT_PG_TEST_URL=<pg-url> python -m pytest tests/test_postgres_h3.py -q || break; done`
- [ ] 若再现死锁：记录死锁日志（参与事务、锁顺序），复核履约/权益/账本写入顺序统一（订单行→用户行→权益→账本），修后重跑 20 轮。
- 通过标准：20/20 全绿，无 DeadlockDetected。
- 证据：20 轮输出存档。
- 回滚：未过则不切 PG 生产，继续 SQLite/沙箱。

## 3. iss/aud 填值

- [ ] 按第 1 项抓到的真实 JWT，填 `DEEPTUTOR_JWT_ISSUER` / `DEEPTUTOR_JWT_AUDIENCE` / `DEEPTUTOR_JWT_UID_CLAIM`（实际值，不编造；为空=不校验，不得宣称已校验）。
- [ ] 重启 billing+overlay，真实登录验 `/api/vip/me` 正常；伪造 iss/aud 的 token 被拒。
- [ ] 旧 token 过期后复验一次。
- 通过标准：真实登录通、伪造拒、日志无误拒。
- 证据：配置 diff（脱敏）、验证日志。
- 回滚：清空 iss/aud 回到不校验（登记风险），或回退配置版本。

## 4. 存量 uid 核对

- [ ] 跑 `scripts/audit_uids.py` / `GET /api/admin/uid_audit`，统计存量 uid 形态（空/超长/空白/邮箱样）与样本。
- [ ] 对照原生签发 claim：存量 uid 若由其他 claim 派生，先做 user_id 映射迁移再切单 claim，否则用户被拆成新计费主体。
- 通过标准：无异常形态未处置，映射迁移（如需）已演练。
- 证据：uid_audit 输出、迁移记录。
- 回滚：映射迁移回滚若涉及恢复备份/DB，一律按第 7 项步骤 5 的硬约束执行（含已支付写入导出补录，否则不恢复 DB），不得在本项直接恢复覆盖；仅回退映射配置/代码且不动 DB 时可直接回退并复验。

## 5. 配置核对

- [ ] `TRUSTED_PROXY_CIDRS` 只填 Caddy 容器实际网段（`docker network inspect` 查子网），不填整个 RFC1918，默认仅回环。
- [ ] `ADMIN_ALLOWED_CIDRS` 填管理来源网段；公网可达且未配置时启动拒绝已验证。
- [ ] mock 守卫：公网组合（wildcard SITE_ADDRESS/非本地 PUBLIC_BASE_URL + mock）启动拒绝；生产 `ALLOW_MOCK_PAYMENTS=false`。第一层支付关闭用 `PAYMENT_PROVIDER=disabled`（守卫跳双渠道密钥、建单/续付 503+审计、回调拒绝不履约），服务器不放未启用渠道假密钥；实测 create/resume 503、notify 拒绝、`/api/vip/me` 正常并留审计证据。
- [ ] `SITE_ADDRESS`=真实域名，Caddy 证书签发成功，`curl -I https://域名` 核 HSTS/安全头；`/admin/usage` 仅内网。
- [ ] Caddy 大文件需求核对（先核需求再定上限）：确认 DeepTutor 原生上传（教材/附件/图片等）实际业务最大文件、前端与上游各自限制；若业务需 >10MB，部署前评估并调整 `request_body max_size`（登记新值与理由、同步本清单与 README），不得部署后才发现上传全挂；若确认 ≤10MB，记录依据（产品口径/原生限制）存档。
- [ ] Caddy 请求体上限 10MB 核对：`caddy/Caddyfile` 全站 `request_body { max_size 10MB }` 在位且 `caddy validate` 通过；注意支付回调另有应用层 `PAYMENT_CALLBACK_MAX_BODY_BYTES`（默认 16384）更严上限，两层不互相替代。
- [ ] 接近上限上传冒烟（真实镜像+Caddy 全链）：用接近上限的文件（如 9MB 左右、或调整后上限的 90%）经真实上传入口上传，须成功落盘并可被后续流程读取/解析；略超上限（如 11MB）须被拒（413/连接拒绝）且前端报错可理解、不挂死不白屏；正常小文件与普通请求不受影响。证据：文件大小、状态码、耗时与前端表现记录。
- [ ] `/admin/usage` 双向实测（缺一不可）：内网来源 `GET /admin/usage` 与 `/admin/usage.js` 均 200、页面可加载四维表（填 Admin Key 后）；公网来源（非 private_ranges，如外部网络/手机流量）同两路径均 **403**，且 `/api/admin/*` 公网同样 403；`/admin/usagefoo` 不被通配吞掉。证据留存两边 curl 状态码与来源说明。
- [ ] 备份恢复演练：`scripts/backup.sh` 真跑，归档含 `billing/billing.db`，解包 `PRAGMA integrity_check=ok` 且行数据可读；PG 部署另做 pg_dump 演练。
- [ ] 死信卷：billing 与 litellm 共用持久卷且可写，启动无告警；死信 list/action 内网可达。
- [ ] 密钥最小注入逐服务清单（对照 `docker-compose.yml` 逐项打勾，`docker compose config` 脱敏核对；多一个少一个都登记）：

  | 服务 | 只应注入的密钥 | 不应出现 |
  |---|---|---|
  | caddy | 无（仅 `SITE_ADDRESS`） | 任何业务密钥 |
  | frontend-injector | 无 | 任何业务密钥 |
  | deeptutor（overlay） | `INTERNAL_API_SECRET`、`DEEPTUTOR_JWT_SECRET`、`LLM_API_KEY`（=LiteLLM master key 的调用凭据） | `ADMIN_API_KEY`、支付渠道密钥、上游 key |
  | billing-service | `DATABASE_URL`、`INTERNAL_API_SECRET`、`DEEPTUTOR_JWT_SECRET`、`ADMIN_API_KEY`、`LITELLM_MASTER_KEY`、`UPSTREAM_OPENAI_API_KEY`、`EPAY_KEY`、`XUNHU_APPID`/`XUNHU_APPSECRET` | —（密钥汇聚点，权限最严） |
  | litellm | `INTERNAL_API_SECRET`、`LITELLM_MASTER_KEY`、`UPSTREAM_OPENAI_API_KEY` | `ADMIN_API_KEY`、`DEEPTUTOR_JWT_SECRET`、支付渠道密钥、DB 连接串 |
  | redis | 无（内网无密码口径，靠网络隔离；如改加密码须同步 billing `REDIS_URL` 并登记） | 任何业务密钥 |

  `.env` 权限 600、不进仓库；沙箱用 mock 上游/沙箱 key 时与生产密钥严格分离，沙箱 `.env` 不得复用生产值。
- 通过标准：逐项核对记录齐全，演练通过。
- 证据：配置清单（脱敏）、备份演练输出、curl 头。
- 回滚：配置版本可直接回退并复验；备份/DB 恢复一律按第 7 项步骤 5 的硬约束执行（含已支付写入导出补录，否则不恢复 DB），不得在本项直接恢复覆盖。

## 6. 两层门槛与两次独立确认

门槛分两层，**两次独立确认**，前一层确认不自动授权后一层：

### 第一层：部署/切流量门槛（不含真实支付）
- [ ] 第 1–5 项全过且证据存档（真实镜像冒烟含逐功能账本标签、PG 死锁 20 轮全绿、iss/aud、uid、配置/密钥/Caddy 大文件与双向实测），且第 7 项回滚演练（选定关停方案）已必做通过。
- [ ] 小江复核、小光验收。
- [ ] **张晓辉第一次独立确认**：仅确认部署/切流量（此时 `PAYMENT_PROVIDER=disabled`、`ALLOW_MOCK_PAYMENTS=false` 且下单入口关闭（可叠加 Caddy 封下单片段双保险）），记录确认时间与范围。

### 第二层：真实支付开启门槛（在第一层已稳定运行后另行确认）
- [ ] 支付渠道沙箱全链（建单/回调/退款/迟到/重复回调）通过，回调验签与时间窗开启；沙箱 key 与生产商户参数分离核对。启用四步缺一不可：第二次独立确认→provider 改 epay/xunhu 填真实商户参数（守卫恢复双渠道全查）→摘 Caddy 封下单片段（如有）→沙箱全链+小流量。
- [ ] 对账与告警就位：订单/账本对账可查，迟到队列有人巡检（24h 目标），metrics 可见，死信巡检责任人明确。
- [ ] **张晓辉第二次独立确认**：单独确认开真实支付（与部署确认分开记录，不得以部署确认代替），记录渠道、开启范围（先小流量/白名单）。
- [ ] 先小流量/白名单开启，观察一周（功能倍率命中率、死信量、退款率）再扩围，扩围另行同步小光。

## 7. 回滚（实际关停步骤 + 沙箱演练 DB 约束）

实际关停（按序执行，先止血后恢复）：
- [ ] 1. 关真实支付（二选一，部署前选定并写死在本清单，演练按选定方案执行）：
  - **禁止**把 `PAYMENT_PROVIDER` 切回 mock 关停：`mock`+`ALLOW_MOCK_PAYMENTS=false` 会被启动守卫拒绝（billing 起不来），`mock`+`true` 公网组合同样被拒；关停期间保持当前 provider 不变（第一层 `disabled`，或已开启支付的 `epay/xunhu`）、`ALLOW_MOCK_PAYMENTS=false` 不变。
  - 方案 A（kill switch）：新增 `PAYMENTS_ENABLED` 开关（**当前代码尚无此开关，选 A 须部署前先实现**：配置项+`/api/pay/create` 与 `/api/pay/resume` 关闭时拒绝建单/续付并审计+测试，回调 `/api/pay/notify/*` 不受开关影响）；关停=置 `PAYMENTS_ENABLED=false` 重启 billing。未实现前不得选 A 或宣称可一键关停。
  - 方案 B（Caddy 封下单，现可执行）：Caddy 对 `/api/pay/create` 与 `/api/pay/resume` 加 `handle` 直接 `respond 503`（维护文案），`caddy validate` 后 reload；`/api/pay/notify/*` 保持反代可达，渠道重试正常履约/入迟到队列；会员页公告暂停充值。恢复=摘除 503 handle 并 reload，小额建单验证。
  - 验证（两方案同）：新建单与续付被拒、已支付订单履约与回调处理不受影响、迟到队列只入队不自动履约；证据留存拒绝响应与回调入账/入队记录。
- [ ] 2. 止流量：Caddy 切回维护页/上一版本配置或摘除域名解析，切流量前先公告；保留 `/api/pay/*` 回调可达以便渠道重试落迟到队列，不直接断回调。
- [ ] 3. 停写：停 billing-service 与 litellm 扣费路径（或置只读），确认无在途履约/扣费事务后再动 DB。
- [ ] 4. 代码/配置回滚到上一 main 与上一版 `.env`（脱敏 diff 存档），重启后复验登录、`/api/vip/me`、账本只读查询、悬浮球。
- [ ] 5. DB 恢复（仅确需时，约束写死）：用部署前备份恢复，恢复前先对现状再做一次备份留证，并导出备份点之后的全部已支付写入（见硬约束⑤）；恢复后先补录该导出并核对订单/账本/权益行数与关键余额抽查，对账差异登记人工处置，不静默覆盖已支付订单。**硬约束**：①恢复前必须已停写（第 3 步完成）且关停方案已生效；②恢复目标路径/连接串打印核对无误才执行，目标不明确立即中止；③只恢复到部署前备份点，备份点之后的已支付订单靠回调重放/迟到队列/人工对账补齐，禁止为赶进度跳过对账直接开流量；④恢复后先只读验证（登录、`/api/vip/me`、账本查询）再逐步恢复流量与支付，支付恢复须重新走第 6 项第二层确认口径同步小光；⑤**已支付写入先导出、后补录，否则不恢复 DB**：停写后、恢复前，必须把备份点之后全部已支付相关写入完整导出并存档校验（至少：已支付/已退款订单及 `trade_no`、金额与状态，token 账本行，权益事件，迟到支付案件，相关审计记录；记录各表行数、金额/余额合计与导出文件校验和，导出须可读回验证）；恢复后须按导出逐项补录/重放（优先幂等路径：回调重放、权益 `source_key` 幂等、账本幂等键，人工补录须留审计），补录后与导出逐项对账（行数、金额、余额、权益到期）全平才可进入④的只读验证与恢复流量；**导出不完整、导出无法读回、补录路径未演练或补录对账不平，任一成立即禁止恢复 DB**——此时保留现状 DB，只做代码/配置回滚与向前修复，不得为赶进度覆盖已支付写入。

回滚演练（必做，部署前完成，未演练不得部署）：
- [ ] 在沙箱按选定关停方案（A 或 B）完整演练一遍关停→验证（建单拒、回调通）→恢复→小额建单验证，记录每步耗时与命令，演练脚本/命令存档可复用。
- [ ] 沙箱演练 DB 约束（演练不得触碰生产数据）：恢复演练只在沙箱/临时实例与沙箱 DB 上做，`DATABASE_URL`/`DATA_ROOT` 指向沙箱目录，演练前打印并核对目标路径，禁止对生产 DB 执行恢复/覆盖类命令；演练须含步骤 5 硬约束⑤全流程：在备份点后造已支付写入→停写→导出并校验→恢复→补录→逐项对账全平，未演练导出补录不得宣称 DB 可恢复。
- [ ] 演练备份用脱敏或沙箱生成数据；如用生产备份副本演练，须加密存放、演练后销毁，`.env` 与密钥不随备份副本扩散。
- [ ] 演练结论（关停/恢复时长、integrity_check、行数核对）存档后，才算第 5 项备份演练与本项回滚演练通过；未演练不得宣称可回滚、不得部署。
