"""会员等级策略、商品 SKU 目录、模型权限与支付配置。"""

import os
from dataclasses import dataclass
from typing import Dict, List, Optional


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
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost").rstrip("/")

# 身份认证：DeepTutor 原生账号 JWT 验签配置
DEEPTUTOR_JWT_SECRET = os.getenv("DEEPTUTOR_JWT_SECRET", "").strip()
DEEPTUTOR_JWT_ALG = os.getenv("DEEPTUTOR_JWT_ALG", "HS256").strip().upper()
# 服务间签名身份令牌（X-DT-Internal-Identity）有效期（秒）
IDENTITY_TOKEN_TTL_SECONDS = int(os.getenv("IDENTITY_TOKEN_TTL", "60") or "60")

# 支付配置
PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "mock").lower()
EPAY_API_URL = os.getenv("EPAY_API_URL", "").strip()
EPAY_PID = os.getenv("EPAY_PID", "").strip()
EPAY_KEY = os.getenv("EPAY_KEY", "").strip()
EPAY_PAY_TYPE = os.getenv("EPAY_PAY_TYPE", "alipay").strip()

XUNHU_API_URL = os.getenv("XUNHU_API_URL", "https://api.xunhupay.com/payment/do.html").strip()
XUNHU_APPID = os.getenv("XUNHU_APPID", "").strip()
XUNHU_APPSECRET = os.getenv("XUNHU_APPSECRET", "").strip()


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
