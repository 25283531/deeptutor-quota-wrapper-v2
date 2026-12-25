"""会员等级策略、商品 SKU 目录、模型权限与支付配置。"""

import os
from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, List, Optional
from urllib.parse import urlparse


@dataclass(frozen=True)
class TierPolicy:
    name: str
    display_name: str
    rank: int
    signup_bonus_tokens: int
    max_concurrency: int
    allowed_models: List[str]


@dataclass(frozen=True)
class ProductSKU:
    sku_id: str
    title: str
    description: str
    price_fen: int  # 单位：分（1990 = 19.90 元）
    grant_tokens: int
    upgrade_tier: Optional[str] = None
    tier_days: int = 0


# LiteLLM 实际暴露并可转发的模型（与 litellm/config.yaml 的 model_name 严格一致）
DELIVERABLE_MODELS: Dict[str, float] = {
    "tutor-fast": 1.0,
    "tutor-pro": 2.0,
}

# 会员权益只承诺可交付模型；不再使用 "*" 通配或未接入的模型名
TIER_POLICIES: Dict[str, TierPolicy] = {
    "free": TierPolicy(
        name="free",
        display_name="体验版 (Free)",
        rank=0,
        signup_bonus_tokens=50_000,
        max_concurrency=2,
        allowed_models=["tutor-fast"],
    ),
    "pro": TierPolicy(
        name="pro",
        display_name="专业版 (Pro)",
        rank=1,
        signup_bonus_tokens=0,
        max_concurrency=5,
        allowed_models=["tutor-fast", "tutor-pro"],
    ),
    "max": TierPolicy(
        name="max",
        display_name="旗舰版 (Max)",
        rank=2,
        signup_bonus_tokens=0,
        max_concurrency=15,
        allowed_models=["tutor-fast", "tutor-pro"],
    ),
}

# 售卖套餐与加油包配置
# 定价约束：所有月卡的单位 Token 价格 <= 加油包单位 Token 价格，且 max 月卡单价 <= pro 月卡单价
# （validate_runtime_config / 测试会强制校验，避免出现"买月卡不如买加油包"的倒挂）
PRODUCT_SKUS: Dict[str, ProductSKU] = {
    "pro_monthly": ProductSKU(
        sku_id="pro_monthly",
        title="专业版月卡 (Pro)",
        description="解锁 tutor-pro 深度推理 + 5 并发 + 120 万 Token；有效期 30 天，到期后剩余 Token 保留",
        price_fen=1990,  # 19.90 元 / 120 万 Token ≈ 16.58 元/百万
        grant_tokens=1_200_000,
        upgrade_tier="pro",
        tier_days=30,
    ),
    "max_monthly": ProductSKU(
        sku_id="max_monthly",
        title="旗舰版月卡 (Max)",
        description="解锁 tutor-fast / tutor-pro 全部可用模型 + 15 并发 + 800 万 Token；有效期 30 天",
        price_fen=9900,  # 99.00 元 / 800 万 Token ≈ 12.38 元/百万
        grant_tokens=8_000_000,
        upgrade_tier="max",
        tier_days=30,
    ),
    "pack_500k": ProductSKU(
        sku_id="pack_500k",
        title="50 万 Token 加油包",
        description="永久有效，直接叠加到当前 Token 余额，不改变会员等级",
        price_fen=990,  # 9.90 元 / 50 万 Token = 19.80 元/百万
        grant_tokens=500_000,
        upgrade_tier=None,
        tier_days=0,
    ),
}

MODEL_MULTIPLIERS: Dict[str, float] = dict(DELIVERABLE_MODELS)


def price_per_million_yuan(sku: ProductSKU) -> Decimal:
    """单位价格：元 / 百万 Token。"""
    return (Decimal(sku.price_fen) * Decimal(1_000_000)) / (
        Decimal(100) * Decimal(sku.grant_tokens)
    )

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:////data/billing.db")
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
INTERNAL_API_SECRET = os.getenv("INTERNAL_API_SECRET", "")
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "")
ADMIN_ALLOWED_CIDRS = os.getenv("ADMIN_ALLOWED_CIDRS", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost").rstrip("/")
# 对外暴露面（审计 H-3）：Caddy 站点地址与宿主机映射端口。compose 会把三者透传给
# billing-service，仅查 PUBLIC_BASE_URL 不能证明服务未通过容器端口/反代对外可达。
SITE_ADDRESS = os.getenv("SITE_ADDRESS", "").strip()
HTTP_PORT = os.getenv("HTTP_PORT", "").strip()
HTTPS_PORT = os.getenv("HTTPS_PORT", "").strip()

# 身份认证：DeepTutor 原生账号 JWT 验签配置
DEEPTUTOR_JWT_SECRET = os.getenv("DEEPTUTOR_JWT_SECRET", "").strip()
DEEPTUTOR_JWT_ALG = os.getenv("DEEPTUTOR_JWT_ALG", "HS256").strip().upper()
# 服务间签名身份令牌（X-DT-Internal-Identity）有效期（秒）
IDENTITY_TOKEN_TTL_SECONDS = int(os.getenv("IDENTITY_TOKEN_TTL", "60") or "60")
# 并发槽位租约有效期（秒），超长流式请求可在到期前调用 /internal/refresh_slot 续期
LEASE_TTL_SECONDS = int(os.getenv("LEASE_TTL_SECONDS", "300") or "300")
def _env_int(name: str, default: int) -> int:
    """整数环境变量解析（审计 L-12）：非法值给出可操作报错，不抛裸 ValueError。"""
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(
            f"启动配置校验失败:\n - {name}={raw!r} 不是整数，请在 .env 中改为整数"
            f"（如 {name}={default}）后重启"
        )


# 待支付订单有效期（分钟，审计 TTL 放宽：默认 30→120），超时自动关闭，
# 关闭后不可续付；关闭后到达的成功回调进迟到付款异常队列人工处置
ORDER_TTL_MINUTES = _env_int("ORDER_TTL_MINUTES", 120)
# 支付回调签名时间窗（审计 M-6，秒）：回调携带 timestamp 类字段时校验其
# 与服务端时间偏差，超窗拒绝防旧签名重放；渠道未携带时间字段时不拦截
# （靠签名+trade_no 唯一+已 paid 幂等防重放）
PAYMENT_CALLBACK_WINDOW_SECONDS = _env_int("PAYMENT_CALLBACK_WINDOW_SECONDS", 900)
# 应用层速率限制开关（默认开启；单进程内存限速，多副本部署请改用网关/WAF 限速）
RATE_LIMIT_ENABLED = os.getenv("RATE_LIMIT_ENABLED", "true").strip().lower() == "true"

# 上游 / LiteLLM 密钥（用于启动配置守卫，不在本服务业务逻辑中使用）
LITELLM_MASTER_KEY = os.getenv("LITELLM_MASTER_KEY", "").strip()
UPSTREAM_OPENAI_API_KEY = os.getenv("UPSTREAM_OPENAI_API_KEY", "").strip()

# 支付配置
PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "").strip().lower()
# mock 支付必须显式开启且仅允许本机地址
ALLOW_MOCK_PAYMENTS = os.getenv("ALLOW_MOCK_PAYMENTS", "false").strip().lower() == "true"
EPAY_API_URL = os.getenv("EPAY_API_URL", "").strip()
EPAY_PID = os.getenv("EPAY_PID", "").strip()
EPAY_KEY = os.getenv("EPAY_KEY", "").strip()
EPAY_PAY_TYPE = os.getenv("EPAY_PAY_TYPE", "alipay").strip()

XUNHU_API_URL = os.getenv("XUNHU_API_URL", "https://api.xunhupay.com/payment/do.html").strip()
XUNHU_APPID = os.getenv("XUNHU_APPID", "").strip()
XUNHU_APPSECRET = os.getenv("XUNHU_APPSECRET", "").strip()

MIN_SECRET_LENGTH = 24
_PLACEHOLDER_MARKERS = (
    "change-me",
    "sk-your-",
    "your-",
    "sk-deeptutor-local-proxy-key",
    "pay.example.com",
)
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def is_placeholder_value(value: str) -> bool:
    low = (value or "").strip().lower()
    return any(marker in low for marker in _PLACEHOLDER_MARKERS)


def is_localhost_url(url: str) -> bool:
    try:
        parsed = urlparse((url or "").strip())
        return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in _LOCAL_HOSTS
    except Exception:
        return False


def _site_address_host(site_address: str) -> str:
    """从 Caddy SITE_ADDRESS 提取 host：':80'/'*' -> ''（通配监听），
    'localhost'/'example.com:443'/'https://example.com' -> 对应 host。"""
    value = (site_address or "").strip()
    if not value:
        return ""
    if "://" in value:
        return (urlparse(value).hostname or "").lower()
    host = value.split("/")[0].strip()
    if host.startswith("["):  # [::1]:80
        end = host.find("]")
        return host[1:end].lower() if end > 0 else host.lower()
    if host.count(":") == 1:
        host = host.split(":")[0]
    return host.strip().lower()


def public_exposure_reasons() -> List[str]:
    """判断当前配置是否可能对外可达（审计 H-3）。

    - PUBLIC_BASE_URL 非本机 -> 公网；
    - SITE_ADDRESS 为通配（:80 / *，compose 默认）或真实域名/IP -> 经 Caddy
      与宿主机端口映射（HTTP_PORT/HTTPS_PORT）对外可达；
    - SITE_ADDRESS 显式 localhost/127.0.0.1/::1 -> 本地开发，不算公网
      （此时端口映射只服务本机站点名）；
    - SITE_ADDRESS 未设置（非 compose 直跑）-> 只看 PUBLIC_BASE_URL。
    """
    reasons: List[str] = []
    if not is_localhost_url(PUBLIC_BASE_URL):
        reasons.append(f"PUBLIC_BASE_URL={PUBLIC_BASE_URL} 非本机地址")
    site = (SITE_ADDRESS or "").strip()
    if site:
        host = _site_address_host(site)
        if host in ("", "*"):
            ports = "/".join(p for p in (HTTP_PORT, HTTPS_PORT) if p) or "80/443"
            reasons.append(
                f"SITE_ADDRESS={site} 为通配监听，宿主机端口 {ports} 对外映射"
            )
        elif host not in _LOCAL_HOSTS:
            reasons.append(f"SITE_ADDRESS={site} 为非本机站点地址")
    return reasons


def mock_payments_allowed() -> bool:
    """mock 支付四重门：provider=mock + 显式开关 + PUBLIC_BASE_URL 本机
    + 无公网暴露面（SITE_ADDRESS/端口映射，审计 H-3）。"""
    return (
        PAYMENT_PROVIDER == "mock"
        and ALLOW_MOCK_PAYMENTS
        and is_localhost_url(PUBLIC_BASE_URL)
        and not public_exposure_reasons()
    )


def is_admin_ip_allowed(host: str) -> bool:
    """可选的管理员来源 IP/CIDR 白名单；未配置时由网关层限制。"""
    if not ADMIN_ALLOWED_CIDRS:
        return True
    import ipaddress

    try:
        ip = ipaddress.ip_address((host or "").strip())
    except ValueError:
        return False
    for item in ADMIN_ALLOWED_CIDRS.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            if "/" in item:
                if ip in ipaddress.ip_network(item, strict=False):
                    return True
            elif ip == ipaddress.ip_address(item):
                return True
        except ValueError:
            continue
    return False


def validate_runtime_config() -> None:
    """启动配置守卫：拒绝空/占位/弱密钥与不安全 mock 组合，失败则抛出 RuntimeError。"""
    errors: List[str] = []
    secrets_to_check = {
        "INTERNAL_API_SECRET": INTERNAL_API_SECRET,
        "ADMIN_API_KEY": ADMIN_API_KEY,
        "DEEPTUTOR_JWT_SECRET": DEEPTUTOR_JWT_SECRET,
        "LITELLM_MASTER_KEY": LITELLM_MASTER_KEY,
        "UPSTREAM_OPENAI_API_KEY": UPSTREAM_OPENAI_API_KEY,
        "EPAY_KEY": EPAY_KEY,
        "XUNHU_APPID": XUNHU_APPID,
        "XUNHU_APPSECRET": XUNHU_APPSECRET,
    }
    for name, value in secrets_to_check.items():
        val = (value or "").strip()
        if not val:
            errors.append(f"{name} 未配置：请在 .env 中设置（可用 openssl rand -hex 32 生成）后重启")
        elif is_placeholder_value(val):
            errors.append(f"{name} 仍为占位/示例值：请替换为真实强随机值（openssl rand -hex 32）后重启")
        elif len(val) < MIN_SECRET_LENGTH:
            errors.append(f"{name} 长度不足 {MIN_SECRET_LENGTH} 个字符（当前 {len(val)}）：请换更长的强随机值后重启")

    epay_url = (EPAY_API_URL or "").strip()
    if not epay_url:
        errors.append("EPAY_API_URL 未配置")
    elif is_placeholder_value(epay_url):
        errors.append("EPAY_API_URL 仍为占位/示例值")
    elif not epay_url.startswith(("http://", "https://")) or len(epay_url) < MIN_SECRET_LENGTH:
        errors.append(f"EPAY_API_URL 必须为 http(s) URL 且长度不少于 {MIN_SECRET_LENGTH} 个字符")

    if PAYMENT_PROVIDER not in ("mock", "epay", "xunhu"):
        errors.append("PAYMENT_PROVIDER 必须显式设为 mock / epay / xunhu 之一")
    elif PAYMENT_PROVIDER == "mock":
        if not ALLOW_MOCK_PAYMENTS:
            errors.append("mock 支付需要显式设置 ALLOW_MOCK_PAYMENTS=true")
        if not is_localhost_url(PUBLIC_BASE_URL):
            errors.append("mock 支付仅允许 PUBLIC_BASE_URL 指向 localhost / 127.0.0.1 / ::1")
        for reason in public_exposure_reasons():
            errors.append(
                f"mock 支付拒绝公网可达组合：{reason}；本地联调请设 SITE_ADDRESS=localhost，"
                "正式收款请改 PAYMENT_PROVIDER=epay/xunhu 并关闭 ALLOW_MOCK_PAYMENTS"
            )
    else:
        if not PUBLIC_BASE_URL.startswith(("http://", "https://")) or is_localhost_url(PUBLIC_BASE_URL):
            errors.append("非 mock 支付要求 PUBLIC_BASE_URL 为可公网访问的 http(s) 地址")
        if PAYMENT_PROVIDER == "epay" and not EPAY_PID:
            errors.append("epay 支付需要配置 EPAY_PID")

    if not (60 <= PAYMENT_CALLBACK_WINDOW_SECONDS <= 86400):
        errors.append(
            f"PAYMENT_CALLBACK_WINDOW_SECONDS={PAYMENT_CALLBACK_WINDOW_SECONDS} "
            "必须在 60~86400 秒之间：请在 .env 中修正（如 900）后重启"
        )
    if LEASE_TTL_SECONDS < 30:
        errors.append("LEASE_TTL_SECONDS 必须不少于 30 秒")
    if not (1 <= ORDER_TTL_MINUTES <= 1440):
        errors.append(f"ORDER_TTL_MINUTES={ORDER_TTL_MINUTES} 必须在 1~1440 分钟之间：请在 .env 中修正（如 120）后重启")

    errors.extend(validate_catalog())

    if errors:
        raise RuntimeError("启动配置校验失败:\n" + "\n".join(f" - {e}" for e in errors))


def validate_catalog() -> List[str]:
    """校验商业目录与会员权益一致性：模型可交付、定价不倒挂、等级引用有效。"""
    errors: List[str] = []
    for tier_name, policy in TIER_POLICIES.items():
        if "*" in policy.allowed_models:
            errors.append(f"等级 {tier_name} 不允许使用通配模型 '*'")
        for model in policy.allowed_models:
            if model not in MODEL_MULTIPLIERS:
                errors.append(f"等级 {tier_name} 声明了未登记计费倍率的模型: {model}")
        if policy.max_concurrency < 1:
            errors.append(f"等级 {tier_name} 并发上限必须 >= 1")
        if policy.signup_bonus_tokens < 0:
            errors.append(f"等级 {tier_name} 注册赠送 Token 不能为负")

    monthly_skus = [s for s in PRODUCT_SKUS.values() if s.upgrade_tier is not None]
    pack_skus = [s for s in PRODUCT_SKUS.values() if s.upgrade_tier is None]
    for sku in PRODUCT_SKUS.values():
        if sku.price_fen <= 0:
            errors.append(f"SKU {sku.sku_id} 价格必须大于 0")
        if sku.grant_tokens <= 0:
            errors.append(f"SKU {sku.sku_id} 发放 Token 必须大于 0")
        if sku.upgrade_tier is not None:
            if sku.upgrade_tier not in TIER_POLICIES or sku.upgrade_tier == "free":
                errors.append(f"SKU {sku.sku_id} 引用了无效等级: {sku.upgrade_tier}")
            if sku.tier_days <= 0:
                errors.append(f"SKU {sku.sku_id} 月卡有效期必须大于 0 天")

    for monthly in monthly_skus:
        for pack in pack_skus:
            if price_per_million_yuan(monthly) > price_per_million_yuan(pack):
                errors.append(
                    f"定价倒挂：{monthly.sku_id} 每百万 Token 单价高于加油包 {pack.sku_id}"
                )
    for low in monthly_skus:
        for high in monthly_skus:
            if low is high:
                continue
            low_rank = TIER_POLICIES.get(low.upgrade_tier, TIER_POLICIES["free"]).rank
            high_rank = TIER_POLICIES.get(high.upgrade_tier, TIER_POLICIES["free"]).rank
            if high_rank > low_rank and price_per_million_yuan(high) > price_per_million_yuan(low):
                errors.append(
                    f"定价倒挂：高等级 {high.sku_id} 每百万 Token 单价高于低等级 {low.sku_id}"
                )
    return errors


def get_tier_policy(tier: str) -> TierPolicy:
    return TIER_POLICIES.get(tier, TIER_POLICIES["free"])


def is_model_allowed(tier: str, model: Optional[str]) -> bool:
    if not model:
        return True
    policy = get_tier_policy(tier)
    return model in policy.allowed_models


def calc_weighted_tokens(model: str, total_tokens: int) -> int:
    """未登记计费倍率的模型一律拒绝，避免新模型按 1.0 倍率静默亏损。"""
    if model not in MODEL_MULTIPLIERS:
        raise ValueError(f"未登记计费倍率的模型: {model}")
    multiplier = MODEL_MULTIPLIERS[model]
    return max(1, int(round(total_tokens * multiplier)))
