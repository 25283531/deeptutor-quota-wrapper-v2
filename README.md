# DeepTutor 零侵入多用户会员、悬浮球与支付回调方案 (v2 - 原生账号版)

本版本在 v1 基础上新增了对 **DeepTutor 原生账号** 的全自动识别，补齐了 **右下角额度悬浮球** 与 **支付下单/幂等回调模块（支持 Mock 联调、易支付 Epay、虎皮椒 XunhuPay）**，全程不修改 DeepTutor 任何一行前后端源码。

## v2 新增核心能力

1. **原生账号验签识别 (`auth_utils.py` + `widget.js` + `sitecustomize.py`)**：
   - `DEEPTUTOR_JWT_SECRET` 验签 DeepTutor 原生 JWT（HS256/384/512，校验签名与 exp/nbf），浏览器透传的同域 Cookie（兼容 PocketBase `pb_auth` / JWT Cookie）及 `localStorage` 中的 JWT 经校验后才被采信。
   - 服务间使用 `INTERNAL_API_SECRET` 签名的短时身份头 `X-DT-Internal-Identity`（含时间戳与 nonce）透传 user_id；不再信任任何客户端自报 Header、`?user_id=` 查询参数或请求体 `user_id`，用户在 DeepTutor 首页登录后，悬浮球和 `/vip` 页面自动识别当前账号。
2. **零侵入右下角额度悬浮球 (`frontend-injector` + `/vip/widget.js`)**：
   - 使用标准 `nginx:alpine` 的 `sub_filter` 在 HTML 的 `</body>` 前注入极简脚本（无需编译 `xcaddy`），并用 Shadow DOM 彻底隔离样式。
   - 实时显示当前会员等级与剩余 Token，低余额红点提醒，点击一键跳转 `/vip` 充值页。
3. **可插拔支付回调与幂等发卡 (`payment.py` + `PaymentOrder`)**：
   - 内置 `mock`（本地一键模拟支付）、`epay`（彩虹易支付）、`xunhu`（虎皮椒）三种模式。
   - 订单履约采用幂等校验，同一订单多次回调绝不重复加额度；会员续费自动顺延到期时间。

## 快速联调与验证

1. 复制 `.env.example` 为 `.env`，用 `openssl rand -hex 32` 为 `INTERNAL_API_SECRET`、`ADMIN_API_KEY`、`DEEPTUTOR_JWT_SECRET`、`LITELLM_MASTER_KEY`、`UPSTREAM_OPENAI_API_KEY`、`EPAY_KEY`、`XUNHU_APPID`、`XUNHU_APPSECRET` 生成不少于 24 字符的强随机值（`DEEPTUTOR_JWT_SECRET` 须与 DeepTutor 原生 JWT 签发密钥一致），并将 `EPAY_API_URL` 从示例域名 `pay.example.com` 改为真实网关地址；任何空值或 `change-me-*` / `your-*` / `sk-your-*` / `sk-deeptutor-local-proxy-key` 占位值都会导致 `billing-service` 启动失败。本地联调保持 `PAYMENT_PROVIDER=mock` + `ALLOW_MOCK_PAYMENTS=true` + `PUBLIC_BASE_URL=http://localhost`。
2. 启动服务：`docker compose up -d --build`
3. 打开 DeepTutor 首页并登录原生账号，确认右下角出现黑色圆角悬浮球并显示当前等级与余额。
4. 点击悬浮球进入 `/vip`，选择任意套餐点击“立即购买” → 在模拟收银台点击“模拟支付成功”，返回 `/vip` 即可看到余额与会员等级实时到账。
5. 正式上线收款时，在 `.env` 将 `PAYMENT_PROVIDER` 改为 `epay` 或 `xunhu`（并关闭 `ALLOW_MOCK_PAYMENTS=false`），填入真实商户参数与公网 `PUBLIC_BASE_URL`；此时 mock 收银台/回调接口一律返回 404，`/api/admin/*` 仅允许内网来源访问。

## 部署与数据目录说明

- `DATA_ROOT`（默认 `./data`）：deeptutor / billing / redis / caddy 的持久化目录都绑定到 `${DATA_ROOT}/<service>`，可指向外置盘（如路由器测试用 `/data/deeptutor-quota-test/data`），不再使用顶层命名卷，备份/迁移直接复制该目录即可。
- `HTTP_PORT` / `HTTPS_PORT`（默认 80 / 443）：Caddy 对外映射端口，便于在 80/443 被路由器管理页（LuCI 等）占用时改用备用端口，如 `HTTP_PORT=18080 HTTPS_PORT=18443`。
- overlay 的 `sitecustomize.py` 会通过镜像 `site-packages` 中的 `.pth` 注入 `sys.path`，避免 DeepTutor 镜像内 supervisor 为后端进程覆盖 `PYTHONPATH=/app` 时钩子失效（1.7.5 实测）。
- 路由器/宿主已有 DeepTutor 时，新的测试栈使用独立 compose 项目名（如 `-p deeptutor-quota-test`）与独立数据目录，不影响现有容器。
- 本地用 `mock` 支付验证时，`PUBLIC_BASE_URL` 需保持 `http://localhost`（启动守卫要求），`mock` 收银台 `pay_url` 为相对路径，从局域网通过 `http://<宿主IP>:<HTTP_PORT>` 访问同样可用。

## 镜像锁定、健康检查与运维

### 镜像 digest 锁定

所有镜像都用 `tag@sha256:<digest>` 固定（`docker compose` 与 `billing-service/Dockerfile`、`deeptutor-overlay/Dockerfile` 默认值一致），升级必须显式改 digest 并跑完 `pytest` 回归，避免上游 `latest`/`main-latest` 漂移导致回调签名或基础镜像变化：

| 服务 | 锁定内容 |
|------|----------|
| `caddy` | `caddy:2-alpine@sha256:003a9780…636f0` |
| `frontend-injector` | `nginx:alpine@sha256:25a0ee12…c2c8` |
| `redis` | `redis:7-alpine@sha256:7f7d30b7…7fbe` |
| `litellm` | `ghcr.io/berriai/litellm:main-latest@sha256:19f8eb4a…dd60` |
| `deeptutor` | `DEEPTUTOR_IMAGE_TAG=1.7.5@sha256:2b7cfd27…d425`（`.env` 可覆盖，格式 `tag@sha256:...`） |
| `billing-service` | `FROM python:3.12-slim@sha256:5b5fe805…5016` |

升级流程：查询新版本 digest → 同步更新 `docker-compose.yml` / `Dockerfile` / `.env.example` → `python -m pytest -q` → 路由器/宿主机 `docker compose up -d --build` → 核对 `docker ps` 全部 `healthy` 与 `/health` 返回。

### 健康检查与启动顺序

- `billing-service` 新增 `GET /health`（返回 `{"status":"ok|error","db":true|false,"redis":true|false}`，DB/Redis 任一异常返回 503；不返回任何密钥），`Dockerfile` 与 compose 均配置 `HEALTHCHECK`。
- 6 个服务全部配置 healthcheck：`caddy` / `frontend-injector` 用 BusyBox `wget` 探测首页；`redis` 用 `redis-cli ping`；`litellm` 探测 `/health/liveliness`；`deeptutor` 沿用镜像自带 `/app/healthcheck.py`。
- `depends_on` 全部改为 `condition: service_healthy`：`redis → billing-service → litellm / deeptutor → frontend-injector → caddy`，避免冷启动窗口把 502 暴露给用户。
- Redis 以 `--appendonly yes --maxmemory 128mb --maxmemory-policy noeviction` 启动（AOF 持久化 + 内存上限）；Redis 端口不对外发布，仅容器网络内可达。

### 数据库与 PostgreSQL

- 默认 `DATABASE_URL=sqlite:////data/billing.db`（WAL + `busy_timeout=30s`，单机足够）；依赖已在 `requirements.lock` 中锁定。
- 需要 PostgreSQL 时设置 `DATABASE_URL=postgresql://user:password@host:5432/billing` 即可，镜像已包含 `psycopg2-binary`；`init_db()` 的 `create_all` 会建表并创建 `(user_id, request_id)` 唯一索引（无需手工迁移）。

### 备份、恢复与回滚

- 备份脚本：`scripts/backup.sh` 会优先用 SQLite 在线备份 API 生成一致性 `billing.db` 快照，并把 `DATA_ROOT` 下 billing/redis/deeptutor/caddy 数据打包到 `backups/deeptutor-quota-backup-<时间戳>.tar.gz`，默认保留 14 天：
  ```sh
  DATA_ROOT=/data/deeptutor-quota-test/data BACKUP_DIR=/data/deeptutor-quota-test/backups sh scripts/backup.sh
  ```
- 恢复：`docker compose -p <项目名> down` → 将备份包解压覆盖 `DATA_ROOT`（`tar -xzf backups/xxx.tar.gz -C "$DATA_ROOT"`）→ `docker compose -p <项目名> up -d`。
- 升级回滚：记录当前 `.env` 的镜像 digest 与 `docker-compose.yml` 提交哈希；出问题时切回上一版 digest，`docker compose up -d --build` 即可回滚（数据库 schema 变更从 `create_all` 出发，建议升级前先执行一次 `scripts/backup.sh`）。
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
- `test_deploy_assets.py`：overlay `.pth`、`DATA_ROOT` 绑定、可配置端口、镜像 digest 锁定、healthcheck 与 `service_healthy` 依赖、依赖锁文件与备份脚本

CI：`.github/workflows/ci.yml` 在 push / PR 到 `main` 时使用 Python 3.12 安装依赖、执行编译检查和 `pytest -q`。
