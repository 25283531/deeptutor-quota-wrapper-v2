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

1. 复制 `.env.example` 为 `.env`，填入上游 LLM API Key，并将 `DEEPTUTOR_JWT_SECRET` 设为与 DeepTutor 原生 JWT 签发密钥一致的强随机值（`PAYMENT_PROVIDER` 默认为 `mock`）。
2. 启动服务：`docker compose up -d --build`
3. 打开 DeepTutor 首页并登录原生账号，确认右下角出现黑色圆角悬浮球并显示当前等级与余额。
4. 点击悬浮球进入 `/vip`，选择任意套餐点击“立即购买” → 在模拟收银台点击“模拟支付成功”，返回 `/vip` 即可看到余额与会员等级实时到账。
5. 正式上线收款时，只需在 `.env` 将 `PAYMENT_PROVIDER` 改为 `epay` 或 `xunhu`，填入商户参数与公网 `PUBLIC_BASE_URL` 即可。
