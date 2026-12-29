# 部署前清单（PREDEPLOY）

> 适用：`25283531/deeptutor-quota-wrapper-v2` 首次部署 / 切流量 / 开真实支付前。
> 原则：逐项打勾、证据留存（命令输出/截图/日志存档到运维记录）、任一门槛未过不部署不开真实支付。
> 基线：main `35a76ba`（批0→1→H1→H2→H3→2→3 + 两次热修 + PR #13 disabled 全合并）；批N0 临时修复入仓后以 N0 合并点为准。

## 1. 真实镜像冒烟（锁定 digest）

- [ ] 拉取锁定镜像并核对 digest（目标服务器 GHCR 已实测可达，仍须预拉全量并核 digest，拉取失败才走 CCR 中转/离线包备选）：`docker pull ghcr.io/hkuds/deeptutor:1.7.7@sha256:288c5a731cfbeed951a5676101372ef076db789cd1858e1ced6e9b84086af594`，`docker images --digests` 与 compose/.env 一致。
- [ ] 沙箱起全栈（mock 支付 + mock 上游或沙箱 key，**不用假 key 冒充真实上游**：上游指向本地 mock 服务或渠道沙箱，`UPSTREAM_OPENAI_API_KEY` 只填沙箱 key）：`docker compose up -d`，各服务 healthcheck 全绿。
- [ ] billing 不可达 fail-closed 实测：沙箱内停 billing-service 后发起新的模型调用（chat/WS），须被拒绝（不放行、不扣费）；已开始的流式可完成，非模型页面不受影响；恢复 billing 后新调用恢复正常且账本无幽灵扣费。证据留存拒绝响应与账本查询。
- [ ] 原生登录：真实账号登录 DeepTutor，抓 JWT 解 payload，记录 claim 集合与 Cookie 名（批N0 机构版实测：Cookie `dt_token`、uid claim=`uid`、无 iss/aud；`DEEPTUTOR_JWT_SECRET` 与 `data/system/auth/auth_secret` 同步核对，`auth.json enabled=true`）。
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
- [ ] SQLite 先行口径（已拍板）：第一层用 SQLite 单 worker/单副本时本项**不关闭、登记顺延**，改做 SQLite 并发冒烟（并发回调只履约/入队一次、并发扣费账本对平）作第一层证据；切 PG 前仍须在 embedded/沙箱 PG 上连跑 H3 PG 并发 **20 轮 × 6 并发全绿**才关闭，未过不切，不得宣称 PG 死锁已关闭。
  命令示例：`for i in $(seq 1 20); do DT_PG_TEST_URL=<pg-url> python -m pytest tests/test_postgres_h3.py -q || break; done`
- [ ] 若再现死锁：记录死锁日志（参与事务、锁顺序），复核履约/权益/账本写入顺序统一（订单行→用户行→权益→账本），修后重跑 20 轮。
- 通过标准：切 PG 时 20/20 全绿，无 DeadlockDetected；SQLite 第一层以并发冒烟+单 worker/WAL 核对为准。
- 证据：20 轮输出存档。
- 回滚：未过则不切 PG 生产，继续 SQLite/沙箱。

## 3. iss/aud 填值

- [ ] 批N0 机构版实测：JWT 无 iss/aud，`DEEPTUTOR_JWT_ISSUER/AUDIENCE` 保持为空=不校验（不得宣称已校验），`DEEPTUTOR_JWT_UID_CLAIM=uid` 两侧一致；将来上游签发带 iss/aud 时再按真实 JWT 填值（不编造）。
- [ ] 重启 billing+overlay，真实登录验 `/api/vip/me` 正常；填值启用后伪造 iss/aud 的 token 须被拒。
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
- [ ] mock 守卫：公网组合（wildcard SITE_ADDRESS/非本地 PUBLIC_BASE_URL + mock）启动拒绝；生产 `ALLOW_MOCK_PAYMENTS=false`。第一层支付关闭用 `PAYMENT_PROVIDER=disabled`（渠道参数可留空但双渠道占位/弱密钥启动拒绝且验签恒 False、建单/续付 503+审计），disabled 写死仅限从未启用真实支付（库中已有 epay/xunhu 订单启动拒绝，服务器不放假密钥，`.env` 渠道项须清空而非保留 `your-*` 占位）；实测 create/resume 503、已验签 notify 入迟到队列不履约回 success、伪造 notify 验签失败拒绝、notify 超 body 上限 413 且拒绝审计采样不刷爆、`/api/vip/me` 正常并留审计证据。
- [ ] 站点地址与 TLS：有备案/443 可达时 `SITE_ADDRESS`=真实域名、Caddy 证书签发成功、`curl -I https://域名` 核 HSTS/安全头；无备案第一层按下方 5.1 阶段 B 形态（隧道或 8443 TLS），不得以明文端口登录/管理冒充已上线。`/admin/usage` 仅内网/隧道。
- [ ] Caddy 大文件需求核对（先核需求再定上限）：确认 DeepTutor 原生上传（教材/附件/图片等）实际业务最大文件、前端与上游各自限制；若业务需 >10MB，部署前评估并调整 `request_body max_size`（登记新值与理由、同步本清单与 README），不得部署后才发现上传全挂；若确认 ≤10MB，记录依据（产品口径/原生限制）存档。
- [ ] Caddy 请求体上限 10MB 核对：`caddy/Caddyfile` 全站 `request_body { max_size 10MB }` 在位且 `caddy validate` 通过；注意支付回调另有应用层 `PAYMENT_CALLBACK_MAX_BODY_BYTES`（默认 16384）更严上限，两层不互相替代。
- [ ] 接近上限上传冒烟（真实镜像+Caddy 全链）：用接近上限的文件（如 9MB 左右、或调整后上限的 90%）经真实上传入口上传，须成功落盘并可被后续流程读取/解析；略超上限（如 11MB）须被拒（413/连接拒绝）且前端报错可理解、不挂死不白屏；正常小文件与普通请求不受影响。证据：文件大小、状态码、耗时与前端表现记录。
- [ ] 管理面双向实测（缺一不可，批N3 必修 6）：公网面 18080 对 `/admin/usage`、`/admin/usage.js`、`/admin/config`、`/api/admin/*` **无条件 403**（含隧道/网桥来源，不得按 private_ranges 放行）；18081 管理面（`caddy/Caddyfile.admin`，宿主机只绑 127.0.0.1、SSH 隧道）同路径 200、页面可加载（填 Admin Key 后），非管理路径 403；`/admin/usagefoo` 不被通配吞掉。证据留存两边 curl 状态码与来源说明。
- [ ] 管理配置页启用前实测+备份口径（批N3 复审登记）：18081 入仓实测按 docs/ADMIN-CONFIG.md「启用前实测与备份口径」逐项留证（双面 403/200、GET/PUT/CSRF、生成文件 0600/目录 0700、清空删明文、在用配置不覆盖、reload 直连 2xx/3xx 不跟随回滚）；备份口径核对：主密钥与 DB 备份分开、生成明文按密钥文件加密备份、恢复顺序（主密钥→DB→needs_refill 核对→生成文件权限）演练一次。未实测不启用管理页保存、不切 litellm `--config`、不宣称热重载。
- [ ] SQLite 单 worker+WAL+备份演练：核 Dockerfile/compose 均 `--workers 1` 且 billing 单副本（不 `--scale>1`）；`PRAGMA journal_mode` 为 `wal`、`busy_timeout` 为 30000；`scripts/backup.sh` 真跑，归档含 `billing/billing.db`，解包到临时目录 `PRAGMA integrity_check=ok` 且订单/账本行数可读，记录演练日期与归档名；PG 部署另做 pg_dump 演练。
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

### 5.1 目标服务器第一层形态（阶段 B，服务器事实已核）

服务器事实：国内腾讯云 2核4G/70G/6Mbps、域名 `250886.xyz` 无备案；**8080 已被占用，第一层改 `HTTP_PORT=18080`**；可用内存约 **2.3G**；**GHCR 可达**（仍预拉核 digest，CCR/离线包仅作失败备选）。

- [ ] **明文禁登录/管理**：`http://250886.xyz:18080` 明文禁止登录与管理（口令/JWT/Admin Key 不得明文传输），安全组不对公网开放 18080（仅隧道落点/健康核对）。阶段 B 登录/管理二选一并实测留证：① SSH 隧道 `ssh -L 18080:127.0.0.1:18080 <server>` → `http://localhost:18080` 登录+`/admin/usage`（仅管理员/SSH 白名单）；② 8443 TLS：`HTTPS_PORT=8443`+DNS-01 签发或外部证书挂载（现 caddy 镜像无 DNS 插件，须换插件镜像或改 Caddyfile `tls` 挂载并 `caddy validate`），`https://250886.xyz:8443` 登录，白名单安全组限源 IP。未完成其一不得开放登录。
- [ ] 配置口径：`SITE_ADDRESS=:80`（容器内监听，宿主机映射 18080）、`HTTP_PORT=18080`、`HTTPS_PORT=8443`、`PUBLIC_BASE_URL=http://250886.xyz:18080`（disabled 守卫公网口径；该明文 URL 不得用于登录/管理，8443 TLS 形态改 `https://250886.xyz:8443`）、`PAYMENT_PROVIDER=disabled`、`ALLOW_MOCK_PAYMENTS=false`、`SIGNUP_BONUS_TOKENS=0`。
- [ ] 注册赠送实测可关闭：`SIGNUP_BONUS_TOKENS=0` 起栈后新注册/首次建档用户余额为 0（`/api/vip/me` 留证），已建档用户余额不变；恢复赠送须改值重启且只影响之后新建档。
- [ ] 内存限额按可用 2.3G 收紧（服务器本地 override，不改仓库 compose；限额为上限非预留）：deeptutor 1024m、litellm 576m、billing-service 320m、redis 160m、caddy 64m、frontend-injector 32m（合计约 2.18G），日志 json-file 10m×3，2G swap 仅缓冲；上线巡检 `docker stats`/OOM，触顶先限并发/白名单再谈升配。
- [ ] 镜像预拉：GHCR 可达口径下窗口前预拉全部锁定 digest 并构建 overlay/billing，`docker images --digests` 逐一核对；失败才走 CCR 私有仓/离线包，改引用须审核且 digest 一致；禁 prune 回滚版。

### 5.2 真实 IP 信任链核查（批N0，先测后定、不放宽）

背景：公网 Caddy（18080）只信 `127.0.0.1/32,::1/128` 的 `CF-Connecting-IP`（`client_ip_headers` 只此一项，不加 XFF）；cloudflared 经宿主机已发布端口入容器时，Caddy 看到的源 IP 可能是 Docker 网桥网关而非回环，真实 IP 可能未被采信，审计/限流/管理员白名单随之失真。

**实测结论（2026-12-28，未闭环）**：服务器实测 `remote_ip`/`client_ip` 全为 `172.22.0.1`（Docker 网桥网关），真实公网 IP 未被采信，信任链断、**尚未修复**。在此之前审计/限流/管理员白名单的 IP 口径一律视为失真，不得对外宣称真实 IP 已通；修复仍按下方二选一经小江审执行，**不放宽信任**（禁止 `private_ranges`/RFC1918/网关 `/24`，`client_ip_headers` 只 `CF-Connecting-IP`）。**N1 注册以此为硬门槛**：未闭环时 `REGISTRATION_REAL_IP_VERIFIED=false`，开启注册启动拒绝，不得以降级口径（IP 限流退化为全局额度）开启；判定+处置+伪造头 5 项全过存档后才可设 `true`。

- [x] 实测：2026-12-28 服务器实测 `remote_ip`/`client_ip` 全 `172.22.0.1`（网关），真实 IP 未采信、未修复（见上）。
- [ ] 判定：`remote_ip=127.0.0.1` 且 `client_ip=`真实公网 IP → 信任链完整，只做下方伪造头实测；两者均为 Docker 网关 IP → 信任链断，按下一项处置，不得先放宽凑合上线。
- [ ] 处置二选一（经小江审后执行）：① 只信该网关 `/32`（`trusted_proxies static <网关>/32`，`client_ip_headers` 仍只 `CF-Connecting-IP`）；② cloudflared 加入 dtnet 直连公网 Caddy 容器（信任面更小，批N0 倾向此项）。**禁止**放宽到 `private_ranges`、RFC1918 或网关所在 `/24`。
- [ ] 伪造头实测 5 项（处置后逐项留证）：① 经隧道正常请求，审计 IP=真实公网 IP；② 经隧道伪造 `CF-Connecting-IP`，审计 IP 不变（以 Cloudflare 注入值为准）；③ 经隧道伪造 `X-Forwarded-For`，审计 IP 不变；④ 绕隧道直连公网 18080（应不通/被安全组拦）伪造两头，不产生可信审计 IP；⑤ 管理面 18081 经 SSH 隧道请求，管理员白名单判定与审计 IP 符合预期（公网来源仍 403）。
- 通过标准：判定结论+处置选择+5 项实测结果齐全存档；未过则登记未验证，限流/审计 IP 口径不得对外宣称。
- 回滚：恢复处置前 Caddyfile 并 reload，复验隧道正常请求。

## 6. 两层门槛与两次独立确认

门槛分两层，**两次独立确认**，前一层确认不自动授权后一层：

### 第一层：部署/切流量门槛（不含真实支付）
- [ ] 第 1–5 项全过且证据存档（真实镜像冒烟含逐功能账本标签、SQLite 并发冒烟（PG 死锁 20 轮顺延登记、切 PG 前关闭）、iss/aud、uid、配置/密钥/Caddy 大文件与双向实测、阶段 B 隧道/8443 TLS 登录形态），且第 7 项回滚演练（选定关停方案）已必做通过。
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
  - **禁止**真实支付开启后切 `PAYMENT_PROVIDER=disabled` 关停：disabled 仅限从未启用真实支付的第一层，库中已有 epay/xunhu 订单时启动守卫直接拒绝；关停只能走下面 A/B，provider 保持 epay/xunhu 与真实商户参数不变。
  - 方案 A（kill switch）：`PAYMENTS_ENABLED=false`（当前代码尚无此开关，选 A 须在开启真实支付前先实现并审核：create/resume 503+审计、notify 验签照常履约/入迟到队列；未实现不得选 A、不得宣称一键关停）。
  - 方案 B（Caddy 封下单，现可执行）：Caddy 对 `/api/pay/create` 与 `/api/pay/resume` 加 `handle` 直接 `respond 503`（维护文案），`caddy validate` 后 reload；`/api/pay/notify/*` 保持反代可达（provider 保持 epay/xunhu，渠道重试正常履约/入迟到队列）；会员页公告暂停充值。恢复=摘除 503 handle 并 reload，小额建单验证。
  - 验证（两方案同）：新建单与续付被拒、已验签回调入迟到队列只入队不自动履约并回 success、伪造回调验签失败拒绝；证据留存拒绝响应与回调入队记录。
- [ ] 2. 止流量：Caddy 切回维护页/上一版本配置或摘除域名解析，切流量前先公告；保留 `/api/pay/*` 回调可达以便渠道重试落迟到队列，不直接断回调。
- [ ] 3. 停写：停 billing-service 与 litellm 扣费路径（或置只读），确认无在途履约/扣费事务后再动 DB。
- [ ] 4. 代码/配置回滚到上一 main 与上一版 `.env`（脱敏 diff 存档），重启后复验登录、`/api/vip/me`、账本只读查询、悬浮球。
- [ ] 5. DB 恢复（仅确需时，约束写死）：用部署前备份恢复，恢复前先对现状再做一次备份留证，并导出备份点之后的全部已支付写入（见硬约束⑤）；恢复后先补录该导出并核对订单/账本/权益行数与关键余额抽查，对账差异登记人工处置，不静默覆盖已支付订单。**硬约束**：①恢复前必须已停写（第 3 步完成）且关停方案已生效；②恢复目标路径/连接串打印核对无误才执行，目标不明确立即中止；③只恢复到部署前备份点，备份点之后的已支付订单靠回调重放/迟到队列/人工对账补齐，禁止为赶进度跳过对账直接开流量；④恢复后先只读验证（登录、`/api/vip/me`、账本查询）再逐步恢复流量与支付，支付恢复须重新走第 6 项第二层确认口径同步小光；⑤**已支付写入先导出、后补录，否则不恢复 DB**：停写后、恢复前，必须把备份点之后全部已支付相关写入完整导出并存档校验（至少：已支付/已退款订单及 `trade_no`、金额与状态，token 账本行，权益事件，迟到支付案件，相关审计记录；记录各表行数、金额/余额合计与导出文件校验和，导出须可读回验证）；恢复后须按导出逐项补录/重放（优先幂等路径：回调重放、权益 `source_key` 幂等、账本幂等键，人工补录须留审计），补录后与导出逐项对账（行数、金额、余额、权益到期）全平才可进入④的只读验证与恢复流量；**导出不完整、导出无法读回、补录路径未演练或补录对账不平，任一成立即禁止恢复 DB**——此时保留现状 DB，只做代码/配置回滚与向前修复，不得为赶进度覆盖已支付写入。

回滚演练（必做，部署前完成，未演练不得部署）：
- [ ] 在沙箱按选定关停方案（A 或 B）完整演练一遍关停→验证（建单拒、回调通）→恢复→小额建单验证，记录每步耗时与命令，演练脚本/命令存档可复用。
- [ ] 沙箱演练 DB 约束（演练不得触碰生产数据）：恢复演练只在沙箱/临时实例与沙箱 DB 上做，`DATABASE_URL`/`DATA_ROOT` 指向沙箱目录，演练前打印并核对目标路径，禁止对生产 DB 执行恢复/覆盖类命令；演练须含步骤 5 硬约束⑤全流程：在备份点后造已支付写入→停写→导出并校验→恢复→补录→逐项对账全平，未演练导出补录不得宣称 DB 可恢复。
- [ ] 演练备份用脱敏或沙箱生成数据；如用生产备份副本演练，须加密存放、演练后销毁，`.env` 与密钥不随备份副本扩散。
- [ ] 演练结论（关停/恢复时长、integrity_check、行数核对）存档后，才算第 5 项备份演练与本项回滚演练通过；未演练不得宣称可回滚、不得部署。
