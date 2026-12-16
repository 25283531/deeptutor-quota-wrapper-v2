"""会员等级策略、商品 SKU 目录、模型权限与支付配置。"""

import os
from dataclasses import dataclass
from typing import Dict, List, Optional
from urllib.parse import urlparse


@dataclass(frozen=True)
class TierPolicy:
    name: str
    display_name: str
    monthly_tokens: int
    max_concurrency: int
    allowed_models: List[str]


@dataclass(frozen=True)
class ProductSKU:
    sku_id: str
    title: str
    description: str
    price_fen: int  # 单位：分（2990 = 29.90 元）
    grant_tokens: int
    upgrade_tier: Optional[str] = None
    tier_days: int = 0


TIER_POLICIES: Dict[str, TierPolicy] = {
    "free": TierPolicy(
        name="free",
        display_name="体验版 (Free)",
        monthly_tokens=50_000,
        max_concurrency=2,
        allowed_models=["tutor-fast", "deepseek-chat", "gpt-4o-mini"],
    ),
    "pro": TierPolicy(
        name="pro",
        display_name="专业版 (Pro)",
        monthly_tokens=1_000_000,
        max_concurrency=5,
        allowed_models=["tutor-fast", "tutor-pro", "deepseek-chat", "deepseek-reasoner", "gpt-4o-mini", "gpt-4o"],
    ),
    "max": TierPolicy(
        name="max",
        display_name="旗舰版 (Max)",
        monthly_tokens=5_000_000,
        max_concurrency=15,
        allowed_models=["*"],
    ),
}

# 售卖套餐与加油包配置
PRODUCT_SKUS: Dict[str, ProductSKU] = {
    "pro_monthly": ProductSKU(
        sku_id="pro_monthly",
        title="专业版月卡 (Pro)",
        description="解锁 tutor-pro 深度推理模型 + 5 并发 + 100 万 Token",
        price_fen=2990,
        grant_tokens=1_000_000,
        upgrade_tier="pro",
        tier_days=30,
    ),
    "max_monthly": ProductSKU(
        sku_id="max_monthly",
        title="旗舰版月卡 (Max)",
        description="解锁全量模型 + 15 并发 + 500 万 Token",
        price_fen=9900,
        grant_tokens=5_000_000,
        upgrade_tier="max",
        tier_days=30,
    ),
    "pack_500k": ProductSKU(
        sku_id="pack_500k",
        title="50 万 Token 加油包",
        description="永久有效，直接叠加到当前余额",
        price_fen=990,
        grant_tokens=500_000,
        upgrade_tier=None,
        tier_days=0,
    ),
}

MODEL_MULTIPLIERS: Dict[str, float] = {
    "tutor-fast": 1.0,
    "deepseek-chat": 1.0,
    "gpt-4o-mini": 1.0,
    "tutor-pro": 2.0,
    "deepseek-reasoner": 2.5,
    "gpt-4o": 3.0,
}

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:////data/billing.db")
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
INTERNAL_API_SECRET = os.getenv("INTERNAL_API_SECRET", "")
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "")
ADMIN_ALLOWED_CIDRS = os.getenv("ADMIN_ALLOWED_CIDRS", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost").rstrip("/")

# 身份认证：DeepTutor 原生账号 JWT 验签配置
DEEPTUTOR_JWT_SECRET = os.getenv("DEEPTUTOR_JWT_SECRET", "").strip()
DEEPTUTOR_JWT_ALG = os.getenv("DEEPTUTOR_JWT_ALG", "HS256").strip().upper()
# 服务间签名身份令牌（X-DT-Internal-Identity）有效期（秒）
IDENTITY_TOKEN_TTL_SECONDS = int(os.getenv("IDENTITY_TOKEN_TTL", "60") or "60")
# 并发槽位租约有效期（秒），超长流式请求可在到期前调用 /internal/refresh_slot 续期
LEASE_TTL_SECONDS = int(os.getenv("LEASE_TTL_SECONDS", "300") or "300")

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


def mock_payments_allowed() -> bool:
    """mock 支付三重门：provider=mock + 显式开关 + PUBLIC_BASE_URL 指向本机。"""
    return (
        PAYMENT_PROVIDER == "mock"
        and ALLOW_MOCK_PAYMENTS
        and is_localhost_url(PUBLIC_BASE_URL)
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
            errors.append(f"{name} 未配置")
        elif is_placeholder_value(val):
            errors.append(f"{name} 仍为占位/示例值")
        elif len(val) < MIN_SECRET_LENGTH:
            errors.append(f"{name} 长度不足 {MIN_SECRET_LENGTH} 个字符")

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
    else:
        if not PUBLIC_BASE_URL.startswith(("http://", "https://")) or is_localhost_url(PUBLIC_BASE_URL):
            errors.append("非 mock 支付要求 PUBLIC_BASE_URL 为可公网访问的 http(s) 地址")
        if PAYMENT_PROVIDER == "epay" and not EPAY_PID:
            errors.append("epay 支付需要配置 EPAY_PID")

    if LEASE_TTL_SECONDS < 30:
        errors.append("LEASE_TTL_SECONDS 必须不少于 30 秒")

    if errors:
        raise RuntimeError("启动配置校验失败:\n" + "\n".join(f" - {e}" for e in errors))


def get_tier_policy(tier: str) -> TierPolicy:
    return TIER_POLICIES.get(tier, TIER_POLICIES["free"])


def is_model_allowed(tier: str, model: Optional[str]) -> bool:
    if not model:
        return True
    policy = get_tier_policy(tier)
    if "*" in policy.allowed_models:
        return True
    return model in policy.allowed_models


def calc_weighted_tokens(model: str, total_tokens: int) -> int:
    multiplier = MODEL_MULTIPLIERS.get(model, 1.0)
    return max(1, int(round(total_tokens * multiplier)))
