# 管理配置页（批N3，仅 18081 管理面）

供应商/模型/key、tutor-fast/tutor-pro 映射、价格倍率、测试连接，
替代手改 `.env`/`config.yaml`。页面 `/admin/config`，接口
`/api/admin/config*`。

## 访问隔离（公网 403）

- 只经 **18081 管理面**（SSH 隧道 `ssh -L 18081:127.0.0.1:18081 <server>`
  后开 `http://localhost:18081/admin/config`）访问。
- 公网面（18080）Caddy 对 `/admin/config*`、`/admin/usage*`、
  `/api/admin/*` **无条件 403**（仓内 `caddy/Caddyfile` 同口径，
  不按来源 IP 放行——隧道后源 IP 可能恒为 Docker 网桥网关私网
  地址，按 `private_ranges` 放行等于误放行公网请求）。
- 管理面（18081）用仓内 `caddy/Caddyfile.admin`：只路由管理
  路径到 billing、其余一律 403；宿主机端口只绑 `127.0.0.1`、
  只经 SSH 隧道访问，不得对公网开放。双面物理分离。
- 接口层再验 `X-Admin-Key` + 管理员来源 IP 白名单
  （`ADMIN_ALLOWED_CIDRS`，未配置仅回环/私网）；写操作另须 CSRF
  token（`POST /api/admin/config/csrf` 先取，30 分钟有效）。
  Admin Key 只存页面内存，不落 storage。

## key 只写、主密钥与备份

- 供应商 key **只写**：接口永不回显明文、**尾 4** 或指纹，只回
  `key_set` 与更新时间；审计只记「哪个供应商 key 变更」，不记
  任何片段。保存时 key 缺席=保留、空串=清除、非空=更换。
- DB 只存密文（HMAC-SHA256 PRF-CTR + encrypt-then-MAC，随机
  nonce，AAD 绑定供应商名 + api_base origin）。**key 绑 host**：
  api_base 主机（scheme/host/port）变更时旧 key 不沿用、不带到
  新主机，保存与测试连接均拒绝，须手工重填 key；旧格式无绑定
  的存量密文同样须重填。**主密钥**
  `ADMIN_CONFIG_MASTER_KEY`（>=32 字符强随机，
  `openssl rand -hex 32`）只经服务器 `.env`（600）注入 billing，
  与 DB 分离；未配置时管理配置接口 503，配置占位/弱值启动拒绝。
- **主密钥备份**：单独保管（密码管理器/离线介质），不要与 DB
  备份放同一处。**丢失后果**：已存供应商 key 密文不可恢复，
  须换新主密钥后在管理页逐个重填 key（倍率/映射非密钥配置
  不受影响）。
- **主密钥轮换（手工重填）**：无自动重加密；流程=停 billing →
  换 `.env` 主密钥 → 启动后在管理页逐个重填各供应商 key 并
  保存。轮换后旧密文 MAC 校验不符，接口 `needs_refill=true`
  明示、保存/测试连接拒绝沿用旧 key，不静默用错 key；未重填
  前倍率等保存也被挡（fail-closed），重填或清除后恢复。

## 映射生成与热重载（文档降级口径）

- 保存时按 active 供应商生成 LiteLLM config 到
  `ADMIN_CONFIG_LITELLM_PATH`（默认共享卷专用子目录
  `/data/litellm/generated/config.generated.yaml`，文件 0600、
  目录 0700，含明文 key 供 LiteLLM 读取，不进仓、不经接口
  回显），临时文件校验后 `os.replace` 原子替换。
- 迁移注意：旧落点 `/data/litellm/config.generated.yaml` 已改
  专用子目录，启用前把服务器 `.env` 的
  `ADMIN_CONFIG_LITELLM_PATH` 同步更新（旧文件不自动删除/
  覆盖，含在用 key 时人工核对后处理）。
- **清空删明文**：清空 active key / 无 active 保存时删除带
  生成标记的明文文件，不留残留（回 `cleared_pending_restart`，
  LiteLLM 重启后失效）。**在用配置保护**：落点已有无生成
  标记的手维护配置（如生产在用 key 配置）时拒绝覆盖、清空
  时不删除（如实回 `cleared_external_config_left`），须人工
  核对迁移，管理页不擅动在用 key。
- **热重载降级**：只有配置了 `ADMIN_CONFIG_RELOAD_URL`
  （内网 LiteLLM 重读端点）且保存时调用成功，才算热重载生效；
  reload 调用失败则回滚旧生成文件并**再次 reload 校验**
  旧配置实际加载、不落库（502）；回滚 reload 校验也失败时
  明确提示人工核对 LiteLLM 实际加载配置，不宣称已回滚生效。
  版本冲突走 CAS 条件 UPDATE 校验 rowcount，冲突回 409 并
  同样回滚文件+校验 reload。
  **未配置 reload 端点时只生成文件、待重启 LiteLLM 生效，
  不宣称热重载**，接口回 `reload_status=generated_pending_restart`。
  首次启用须把 litellm 的 `--config` 切到生成文件路径并重启
  一次核对（在途请求按旧映射完成、新请求走新映射）。
- 倍率（模型/功能/最低消费）与配置同事务生成新
  `pricing_version`（按待保存倍率快照），**DB commit 成功后**
  才应用到 billing 进程（只 `update` 不 `clear`，无空窗）；
  commit 失败倍率不生效、生成文件回滚、DB 不落库。历史订单/
  账本快照不变；重启时从配置表回载。倍率组合敞口超
  `MAX_EXPOSURE_TOKENS_PER_USER` 拒绝保存。
- 版本冲突：保存须带 `expected_version`，与当前不一致回 409，
  刷新后重试。PUT 全程进程锁串行（读行→生成文件→reload→
  CAS→commit→应用倍率），并发保存一成一 409、文件与 DB 一致
  （billing 单 worker 前提，见部署清单单副本核对）。
- **reload 主机策略与禁重定向**：reload 请求带 LiteLLM master
  key，只发往回环/RFC1918/ULA、单标签 Docker 服务名（如
  `litellm`）、`.local`/`.internal` 或 allowlist 主机；公网
  域名/IP、云元数据地址、单标签纯数字/十六进制非规范 IP
  主机（如 `2130706433`、`0xa9fea9fe`，allowlist 也不放行）
  一律不发。3xx 重定向不跟随、判失败
  回滚（防 master key 被带往重定向目标）。

## 测试连接（SSRF 防护）

- `POST /api/admin/config/test-connection` 对
  `{api_base}/models` 发 GET 验连通与 key，不回显 key/响应正文。
- 仅 https；明文 http/私网目标须主机名在
  `ADMIN_CONFIG_TEST_ALLOW_HOSTS` 显式 allowlist（内网供应商）。
- **端口白名单**：api_base/测试连接端口须在
  `ADMIN_CONFIG_ALLOWED_PORTS`（默认仅 443；内网非标端口如
  11434 须显式登记，并同步登记 allowlist 主机）。api_base 与
  key 含 CRLF/空白/控制字符一律拒绝（头注入防护）。
- **保存拒私网/元数据**：api_base 主机为私网/回环/链路本地
  （含 169.254.169.254）/保留/转换内嵌私网 IP 字面量、
  localhost/.local/.internal 等内网名、metadata 主机名或
  非规范数字 IP 写法（2130706433、0x7f000001 等）时保存即
  拒绝；内网供应商须登记 allowlist 主机（+端口白名单）才放行。
- DNS 解析后逐 IP 校验公网单播（私网/保留/组播/CGNAT/文档段/
  IPv4-mapped/6to4/Teredo/NAT64 内嵌私网均拒），连接钉住已
  校验 IP（TLS SNI/证书校验仍按原主机名），防 DNS rebinding；
  不跟随重定向，超时 5 秒、响应上限 64KB。结果与拒绝均审计
  （脱敏）。残余：域名保存时不解析校验，LiteLLM 调用时解析
  结果可变，靠测试连接校验 + LiteLLM 网络隔离兜底。

## 启用前实测与备份口径（登记，未实测不启用）

- [ ] **18081 入仓实测**（启用管理页保存功能前，服务器实测
  留证）：18080 公网面 `/admin/config`、`/api/admin/*` 无条件
  403；18081 经 SSH 隧道同路径 200、页面加载、填 Admin Key
  后 GET/PUT/CSRF 全流程通；非管理路径 403；保存生成文件
  0600/目录 0700、清空删明文、无标记在用配置不覆盖；reload
  端点契约（直连 2xx、3xx 不跟随判失败回滚）与回滚 reload
  校验各演练一次。证据：两边 curl 状态码、文件权限、审计行
  （脱敏）。未实测前只按「生成待重启」口径，不宣称热重载，
  不切 litellm `--config` 到生成文件。
- [ ] **备份口径**：主密钥单独备份（密码管理器/离线，与 DB
  备份分开存放）；DB 备份含 `admin_config_state` 密文行；
  生成文件含明文 key，按密钥文件对待——备份加密、权限 0600、
  不进仓、不与主密钥同处。恢复顺序：先恢复 `.env` 主密钥 →
  恢复 DB → 核对 `needs_refill` 全 false → 再生成/核对生成
  文件权限；主密钥丢失或不符时逐个手工重填供应商 key，
  不得拿生成文件明文反推回填（防明文扩散）。

## 不做 / 残余

- 注册仍挡（真实 IP 硬门槛未过）、真实支付仍关，本批不触碰。
- 生成文件含明文 key 是 LiteLLM 读取所必需：共享卷权限与备份
  范围须按密钥文件对待，备份加密、恢复后核对权限 0600。
- reload 端点契约须在服务器实测（LiteLLM 版本差异），未实测
  前按「待重启」口径运营，不宣称已热重载。
