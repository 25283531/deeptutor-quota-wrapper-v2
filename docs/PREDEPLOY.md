# 部署前清单（PREDEPLOY）

> 适用：`25283531/deeptutor-quota-wrapper-v2` 首次部署 / 切流量 / 开真实支付前。
> 原则：逐项打勾、证据留存（命令输出/截图/日志存档到运维记录）、任一门槛未过不部署不开真实支付。
> 基线：main `8ab59d9`（批0→1→H1→H2→H3→2→3 + 两次热修全合并）。

## 1. 真实镜像冒烟（锁定 digest）

- [ ] 拉取锁定镜像并核对 digest：`docker pull ghcr.io/hkuds/deeptutor:1.7.7@sha256:288c5a731cfbeed951a5676101372ef076db789cd1858e1ced6e9b84086af594`，`docker images --digests` 与 compose/.env 一致。
- [ ] 沙箱起全栈（mock 支付、假模型 key）：`docker compose up -d`，各服务 healthcheck 全绿。
- [ ] 原生登录：真实账号登录 DeepTutor，抓 JWT 解 payload，记录 claim 集合（uid claim 名、exp、iss、aud）与 Cookie 名（预期 `pb_auth`）。
- [ ] 守卫路径身份透传：`/api/chat`、`/api/solve`、`/api/research`、`/api/question`、WS 均带签名身份，未登录/伪造头被拒（fail-closed）。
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
- 回滚：恢复映射前备份（见第 5 项备份）。

## 5. 配置核对

- [ ] `TRUSTED_PROXY_CIDRS` 只填 Caddy 容器实际网段（`docker network inspect` 查子网），不填整个 RFC1918，默认仅回环。
- [ ] `ADMIN_ALLOWED_CIDRS` 填管理来源网段；公网可达且未配置时启动拒绝已验证。
- [ ] mock 守卫：公网组合（wildcard SITE_ADDRESS/非本地 PUBLIC_BASE_URL + mock）启动拒绝；生产 `ALLOW_MOCK_PAYMENTS=false`。
- [ ] `SITE_ADDRESS`=真实域名，Caddy 证书签发成功，`curl -I https://域名` 核 HSTS/安全头；`/admin/usage` 仅内网。
- [ ] 备份恢复演练：`scripts/backup.sh` 真跑，归档含 `billing/billing.db`，解包 `PRAGMA integrity_check=ok` 且行数据可读；PG 部署另做 pg_dump 演练。
- [ ] 死信卷：billing 与 litellm 共用持久卷且可写，启动无告警；死信 list/action 内网可达。
- [ ] 密钥最小注入：各服务只拿所需密钥，无跨服务扩散；`.env` 权限 600。
- 通过标准：逐项核对记录齐全，演练通过。
- 证据：配置清单（脱敏）、备份演练输出、curl 头。
- 回滚：配置版本回退 + 备份恢复。

## 6. 真实支付开启门槛与回滚

门槛（全满足才开）：
- [ ] 第 1–5 项全过且证据存档；小江复核、小光验收、张晓辉确认。
- [ ] 支付渠道沙箱全链（建单/回调/退款/迟到/重复回调）通过，回调验签与时间窗开启。
- [ ] 对账与告警就位：订单/账本对账可查，迟到队列有人巡检（24h 目标），metrics 可见。
- [ ] 先小流量/白名单开启，观察一周（功能倍率命中率、死信量、退款率）再扩围。
回滚：
- [ ] 一键关真实支付（切回 mock/关闭下单入口），已支付订单履约不受影响。
- [ ] 代码回滚到上一 main，配置回滚，DB 用部署前备份恢复（先停写）。
- [ ] 回滚后复验登录、me、账本只读查询。
