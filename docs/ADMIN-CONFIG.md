# 管理配置页（批N3，仅 18081 管理面）

供应商/模型/key、tutor-fast/tutor-pro 映射、价格倍率、测试连接，
替代手改 `.env`/`config.yaml`。页面 `/admin/config`，接口
`/api/admin/config*`。

## 访问隔离（公网 403）

- 只经 **18081 管理面**（SSH 隧道 `ssh -L 18081:127.0.0.1:18081 <server>`
  后开 `http://localhost:18081/admin/config`）访问。
- 公网面（18080）Caddy 对 `/admin/config*`、`/api/admin/*` 一律
  **403**（仓内 `caddy/Caddyfile` 同口径：仅 `private_ranges` 来源
  放行、其余 `respond 403`；双 Caddy 部署 override 须保持公网
  18080 无条件封管理路径、管理 18081 才路由到 billing）。
- 接口层再验 `X-Admin-Key` + 管理员来源 IP 白名单
  （`ADMIN_ALLOWED_CIDRS`，未配置仅回环/私网）；写操作另须 CSRF
  token（`POST /api/admin/config/csrf` 先取，30 分钟有效）。
  Admin Key 只存页面内存，不落 storage。

## key 只写、主密钥与备份

- 供应商 key **只写**：接口永不回显明文、**尾 4** 或指纹，只回
  `key_set` 与更新时间；审计只记「哪个供应商 key 变更」，不记
  任何片段。保存时 key 缺席=保留、空串=清除、非空=更换。
- DB 只存密文（HMAC-SHA256 PRF-CTR + encrypt-then-MAC，随机
  nonce，AAD 绑定供应商名）。**主密钥**
  `ADMIN_CONFIG_MASTER_KEY`（>=32 字符强随机，
  `openssl rand -hex 32`）只经服务器 `.env`（600）注入 billing，
  与 DB 分离；未配置时管理配置接口 503，配置占位/弱值启动拒绝。
- **主密钥备份**：单独保管（密码管理器/离线介质），不要与 DB
  备份放同一处。**丢失后果**：已存供应商 key 密文不可恢复，
  须换新主密钥后在管理页逐个重填 key（倍率/映射非密钥配置
  不受影响）。
- **主密钥轮换**：当前无自动重加密；流程=停 billing → 换
  `.env` 主密钥 → 启动后在管理页重填各供应商 key 并保存
  （旧密文解密失败会明确报错，不静默用错 key）。

## 映射生成与热重载（文档降级口径）

- 保存时按 active 供应商生成 LiteLLM config 到
  `ADMIN_CONFIG_LITELLM_PATH`（默认共享卷
  `/data/litellm/config.generated.yaml`，权限 0600，含明文 key
  供 LiteLLM 读取，不进仓、不经接口回显），临时文件校验后
  `os.replace` 原子替换。
- **热重载降级**：只有配置了 `ADMIN_CONFIG_RELOAD_URL`
  （内网 LiteLLM 重读端点）且保存时调用成功，才算热重载生效；
  reload 调用失败则回滚旧生成文件且不落库（502）。
  **未配置 reload 端点时只生成文件、待重启 LiteLLM 生效，
  不宣称热重载**，接口回 `reload_status=generated_pending_restart`。
  首次启用须把 litellm 的 `--config` 切到生成文件路径并重启
  一次核对（在途请求按旧映射完成、新请求走新映射）。
- 倍率（模型/功能/最低消费）保存即在 billing 进程生效并生成新
  `pricing_version`，历史订单/账本快照不变；重启时从配置表
  回载。倍率组合敞口超 `MAX_EXPOSURE_TOKENS_PER_USER` 拒绝保存。
- 版本冲突：保存须带 `expected_version`，与当前不一致回 409，
  刷新后重试（防两人/两页互相覆盖）。

## 测试连接（SSRF 防护）

- `POST /api/admin/config/test-connection` 对
  `{api_base}/models` 发 GET 验连通与 key，不回显 key/响应正文。
- 仅 https；明文 http/私网目标须主机名在
  `ADMIN_CONFIG_TEST_ALLOW_HOSTS` 显式 allowlist（内网供应商）。
- DNS 解析后逐 IP 校验公网地址，连接钉住已校验 IP（TLS SNI/
  证书校验仍按原主机名），防 DNS rebinding；不跟随重定向，
  超时 5 秒、响应上限 64KB。结果与拒绝均审计（脱敏）。

## 不做 / 残余

- 注册仍挡（真实 IP 硬门槛未过）、真实支付仍关，本批不触碰。
- 生成文件含明文 key 是 LiteLLM 读取所必需：共享卷权限与备份
  范围须按密钥文件对待，备份加密、恢复后核对权限 0600。
- reload 端点契约须在服务器实测（LiteLLM 版本差异），未实测
  前按「待重启」口径运营，不宣称已热重载。
