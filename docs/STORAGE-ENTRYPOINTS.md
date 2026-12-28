# 存储入口覆盖清单（批 N2，小江必改入仓）

> 目的：把「哪些入口被存储配额守卫覆盖、哪些没有、哪些待服务器
> 实测」写死在仓里，避免口头宣称全覆盖。上游 DeepTutor 实际知识库
> 路由未在服务器实测前，本清单的「待实测」项一律不得宣称已覆盖；
> 实测后按结果更新本文件与 `STORAGE_GUARD_PATHS`，并在 PR 中说明。

## 已覆盖（代码强制，有测试）

| 入口 | 方法 | 强制点 | 行为 |
|---|---|---|---|
| `/api/knowledge*`、`/api/kb*`、`/api/v1/knowledge*`、`/api/v1/kb*`（`STORAGE_GUARD_PATHS` 可配） | POST/PUT/PATCH | overlay `QuotaContextASGIMiddleware` → billing `POST /internal/storage/check`（签名身份） | 写前预检配额/冻结/文件数/磁盘总闸/embedding 预估；拒绝 507；billing 不可达 fail-closed |
| 同上（chunked 无 Content-Length / 声明长度造假） | POST/PUT/PATCH | overlay 流式计数 vs billing `reservation_bytes` 预留上限 | 超预留上限流式中止（507，响应已开始则断流）；半成品不自动删，下次扫描计入 |
| 新注册 | POST `/api/register*` | billing `_registration_unavailable` 查磁盘总闸 | 磁盘 >=80% 暂停新注册 |
| 向量化出站调用 | POST `*/embeddings`（经 LiteLLM） | overlay `feature_for_outbound` + LiteLLM callback `call_type=embedding/aembedding` | 真向量化打标 `feature=embedding` 扣减；知识库写请求内的 chat 调用不误标 |
| 管理员核算 | POST `/api/admin/storage/scan`、`/report`，GET `/api/admin/storage` | billing admin 鉴权+审计 | 扫描/上报/总览；核算零值不覆盖已上报正用量 |

## 明确不守卫（设计口径）

| 入口 | 原因 |
|---|---|
| 知识库 GET（读）、DELETE（删） | 超限冻结不删：存量可读可删，删除是解冻路径 |
| 对话/推理入口（`/api/chat` 等） | 走额度守卫（402），不占存储配额；其中产生的向量化调用按上表打标 |
| `/api/vip/storage`、`/api/admin/storage*` | billing 自身接口，admin 鉴权/本人登录态 |

## 待服务器实测（未核对不宣称覆盖）

- [ ] 上游知识库实际路由全集：上传、建库、导入 URL、批量导入、
      重建索引、附件/图片上传等是否都在 `STORAGE_GUARD_PATHS`
      前缀内；不在的补前缀或登记为残余风险经小江确认。
- [ ] WebSocket 通道是否能触发知识库写入（能则 WS 写路径须纳入
      守卫或登记残余）。
- [ ] 后台异步索引/向量化任务的出站是否经 LiteLLM `/embeddings`
      （直连供应商则不扣减，须改走 LiteLLM 或登记残余）。
- [ ] 用户数据目录布局是否确为 `<STORAGE_SCAN_ROOT>/<user_id>/`
      （uid 口径与 JWT `uid` claim 一致）；不一致时扫描为 None、
      核算退化为管理员上报，不得宣称已自动核算。
- [ ] 并发多请求同时上传的预留竞态：单请求预留上限已强制，
      并发合计仍可能短时超配额（Caddy `request_body 10MB` 兜底
      单请求）；是否需要 billing 侧预留台账由小江判定后另批。

## 核算口径备忘

- 目录实际占用含向量索引；符号链接不跟随；user_id 防目录穿越。
- 用户目录缺失/扫描根缺失 = 未核算（None），**零值不覆盖**
  已记录正用量；目录存在且为空才是确认零值。管理员上报正用量
  不被空目录扫描抹掉，确已清空由管理员显式上报 0（审计）。
- 超限冻结新增、存量永不自动删、宽限 30 天保留期。
