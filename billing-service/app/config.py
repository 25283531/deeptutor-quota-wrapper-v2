"""会员等级策略、商品 SKU 目录、模型权限与支付配置。"""

import math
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

# 功能倍率（批2 P0-2）：守卫路径映射功能标签，计费=模型倍率×功能倍率。
# 起始全 1.0 观察一周再调；env JSON 覆盖（如 FEATURE_MULTIPLIERS_JSON=
# '{"research":1.5}'），未登记功能 fail-closed，缺失标签按 chat 登记口径。
# embedding（批N2）：知识库向量化成本计入额度扣减，不再免费/漏记
FEATURES = ("chat", "solve", "research", "question", "embedding")
_DEFAULT_FEATURE_MULTIPLIERS: Dict[str, float] = {f: 1.0 for f in FEATURES}
# 最低消费（weighted tokens）：仅 research/question 小额，配置化可调
_DEFAULT_FEATURE_MIN_TOKENS: Dict[str, int] = {
    "chat": 0, "solve": 0, "research": 100, "question": 50, "embedding": 0,
}


def _feature_overrides(name, defaults, cast, minimum):
    import json as _json
    raw = (os.getenv(name, "") or "").strip()
    out = dict(defaults)
    if not raw:
        return out
    try:
        data = _json.loads(raw)
    except ValueError:
        raise RuntimeError(f"启动配置校验失败:\n - {name} 不是合法 JSON，请在 .env 中修正后重启")
    if not isinstance(data, dict):
        raise RuntimeError(f"启动配置校验失败:\n - {name} 须为 JSON 对象，请在 .env 中修正后重启")
    for key, val in data.items():
        if key not in defaults:
            raise RuntimeError(f"启动配置校验失败:\n - {name} 含未登记功能 {key!r}（仅 {sorted(defaults)}）")
        # bool 是 int 子类，须先拒；min_tokens 只接受 JSON 整数（拒 float，
        # 含 100.0）；倍率拒 NaN/±Inf（Python json 默认会解析这些字面量，
        # 且 NaN 与 minimum 比较恒 False 会绕过下限校验）。
        if isinstance(val, bool):
            raise RuntimeError(f"启动配置校验失败:\n - {name}.{key}={val!r} 不是数值")
        if cast is int and not isinstance(val, int):
            raise RuntimeError(f"启动配置校验失败:\n - {name}.{key}={val!r} 须为整数")
        try:
            num = cast(val)
        except (TypeError, ValueError, OverflowError):
            raise RuntimeError(f"启动配置校验失败:\n - {name}.{key}={val!r} 不是数值")
        if cast is float and not math.isfinite(num):
            raise RuntimeError(f"启动配置校验失败:\n - {name}.{key}={val!r} 不是有限数值")
        if num < minimum:
            raise RuntimeError(f"启动配置校验失败:\n - {name}.{key}={num} 不得小于 {minimum}")
        out[key] = num
    return out


FEATURE_MULTIPLIERS: Dict[str, float] = _feature_overrides(
    "FEATURE_MULTIPLIERS_JSON", _DEFAULT_FEATURE_MULTIPLIERS, float, 0.0001)
FEATURE_MIN_TOKENS: Dict[str, int] = _feature_overrides(
    "FEATURE_MIN_TOKENS_JSON", _DEFAULT_FEATURE_MIN_TOKENS, int, 0)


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
# 受信代理链（批H2）：仅这些 CIDR 的直连来源可透传 X-Forwarded-For；
# 解析时从链尾剥离受信代理，首个非受信地址为真实 IP。默认仅回环，
# compose 部署须显式配置 Caddy 容器网段（勿填整个 RFC1918）。伪造 XFF 不生效。
TRUSTED_PROXY_CIDRS = os.getenv("TRUSTED_PROXY_CIDRS", "127.0.0.0/8,::1/128").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost").rstrip("/")
# 对外暴露面（审计 H-3）：Caddy 站点地址与宿主机映射端口。compose 会把三者透传给
# billing-service，仅查 PUBLIC_BASE_URL 不能证明服务未通过容器端口/反代对外可达。
SITE_ADDRESS = os.getenv("SITE_ADDRESS", "").strip()
HTTP_PORT = os.getenv("HTTP_PORT", "").strip()
HTTPS_PORT = os.getenv("HTTPS_PORT", "").strip()

# 身份认证：DeepTutor 原生账号 JWT 验签配置
DEEPTUTOR_JWT_SECRET = os.getenv("DEEPTUTOR_JWT_SECRET", "").strip()
DEEPTUTOR_JWT_ALG = os.getenv("DEEPTUTOR_JWT_ALG", "HS256").strip().upper()
# canonical uid 单 claim（批H2）：只认此 claim，不再多 claim 优先级兜底。
# 存量迁移提醒：切换前须核对原生签发实际 claim；若存量用户 uid 由其他
# claim 派生，先做 user_id 映射迁移或将本项设为实际 claim 名再上线，
# 否则同一用户会被拆成新计费主体（余额/订单查不到）。
DEEPTUTOR_JWT_UID_CLAIM = os.getenv("DEEPTUTOR_JWT_UID_CLAIM", "uid").strip() or "uid"
# iss/aud 配置化校验（批H2）：配置后必须精确匹配；为空表示不校验
# iss/aud（原生签发未确认前不误 claim 已校验，见 README 登记口径）。
DEEPTUTOR_JWT_ISSUER = os.getenv("DEEPTUTOR_JWT_ISSUER", "").strip()
DEEPTUTOR_JWT_AUDIENCE = os.getenv("DEEPTUTOR_JWT_AUDIENCE", "").strip()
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


# 新用户首次建档一次性赠送（free 档）：env 可关（=0），部署第一层
# 白名单内测建议设 0，防任何能访问入口者注册即刷额度；改值只影响
# 之后新建档用户，不追溯已建档余额。负数/过大由启动守卫拒绝。
SIGNUP_BONUS_TOKENS = _env_int("SIGNUP_BONUS_TOKENS", 50_000)
# N1 自助注册开关（批N0 登记）：默认关；N1 实现并过审前设 true
# 由启动守卫拒绝（fail-closed），防误开半成品注册入口。
REGISTRATION_ENABLED = os.getenv("REGISTRATION_ENABLED", "false").strip().lower() == "true"
# 批N1 注册赠送/防刷口径（D1-D3 推荐拍板）：邀请码（逗号分隔，只存服务器
# .env）、赠送 30 天过期、赠送池单日/总盘上限、单小时异常自动 kill。
REGISTRATION_INVITE_CODES = [
    c.strip() for c in os.getenv("REGISTRATION_INVITE_CODES", "").split(",") if c.strip()
]
REGISTRATION_KILL_SWITCH = os.getenv("REGISTRATION_KILL_SWITCH", "false").strip().lower() == "true"
# 真实 IP 硬门槛（小江 N1 必改）：默认未验证；只有 PREDEPLOY 5.2 判定 +
# 伪造头 5 项实测全过并存档后，运维才可设 true。未设时开启注册启动拒绝，
# 不得以“IP 限流退化为全局额度”降级开启。
REGISTRATION_REAL_IP_VERIFIED = os.getenv("REGISTRATION_REAL_IP_VERIFIED", "false").strip().lower() == "true"
REGISTRATION_MAX_PER_HOUR = _env_int("REGISTRATION_MAX_PER_HOUR", 100)
# 批N2 存储分档（D4/D5 拍板）：free 100MB / pro 1GB / max 5GB（MiB 口径，
# env 可调但须单调递增，启动守卫校验）；超限冻结新增不删存量，宽限
# 30 天保留期（宽限后仍不自动删，管理员删除须审计）；磁盘总闸 80%
# 暂停新增上传与新注册；embedding 索引占用计入用量、向量化 token
# 计入额度扣减（feature=embedding）。
STORAGE_QUOTA_MB = {
    "free": _env_int("STORAGE_QUOTA_FREE_MB", 100),
    "pro": _env_int("STORAGE_QUOTA_PRO_MB", 1024),
    "max": _env_int("STORAGE_QUOTA_MAX_MB", 5120),
}
STORAGE_MAX_FILES = {
    "free": _env_int("STORAGE_MAX_FILES_FREE", 200),
    "pro": _env_int("STORAGE_MAX_FILES_PRO", 2000),
    "max": _env_int("STORAGE_MAX_FILES_MAX", 10000),
}
STORAGE_GRACE_DAYS = _env_int("STORAGE_GRACE_DAYS", 30)
STORAGE_DISK_GATE_PERCENT = _env_int("STORAGE_DISK_GATE_PERCENT", 80)
# 用量核算根：compose 将 deeptutor 数据卷只读挂到 billing 此路径，
# 按 <root>/<user_id>/... 目录实际占用（含向量索引）扫描；为空=只用
# 管理员上报/已记录用量（不宣称已核算）。磁盘总闸以此路径所在盘为准，
# 为空时以 /data 为准。
STORAGE_SCAN_ROOT = os.getenv("STORAGE_SCAN_ROOT", "/deeptutor-data").strip()
# embedding 预估：上传前按 incoming_bytes/此值估 token，要求余额覆盖
STORAGE_EMBEDDING_BYTES_PER_TOKEN = _env_int("STORAGE_EMBEDDING_BYTES_PER_TOKEN", 4)


def storage_quota_bytes(tier: str) -> int:
    return int(STORAGE_QUOTA_MB.get((tier or "free").strip().lower(),
                                     STORAGE_QUOTA_MB["free"])) * 1024 * 1024


def storage_max_files(tier: str) -> int:
    return int(STORAGE_MAX_FILES.get((tier or "free").strip().lower(),
                                      STORAGE_MAX_FILES["free"]))
SIGNUP_BONUS_EXPIRE_DAYS = _env_int("SIGNUP_BONUS_EXPIRE_DAYS", 30)
SIGNUP_BONUS_DAILY_CAP_TOKENS = _env_int("SIGNUP_BONUS_DAILY_CAP_TOKENS", 2_500_000)
# 赠送池总盘硬上限 500 万（小江 N1 必改）：默认即上限，配置不得超过/取消
SIGNUP_BONUS_TOTAL_CAP_TOKENS = _env_int("SIGNUP_BONUS_TOTAL_CAP_TOKENS", 5_000_000)
# 上游建号（管理员服务账号令牌只存服务器 .env 600，不进仓不经聊天）
DEEPTUTOR_INTERNAL_URL = os.getenv("DEEPTUTOR_INTERNAL_URL", "").strip()
DEEPTUTOR_ADMIN_TOKEN = os.getenv("DEEPTUTOR_ADMIN_TOKEN", "").strip()
# 邮箱验证 SMTP（开启注册必填；凭据只存服务器 .env）
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = _env_int("SMTP_PORT", 587)
SMTP_USERNAME = os.getenv("SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", "").strip()
SMTP_STARTTLS = os.getenv("SMTP_STARTTLS", "true").strip().lower() == "true"
# 待支付订单有效期（分钟，审计 TTL 放宽：默认 30→120），超时自动关闭，
# 关闭后不可续付；关闭后到达的成功回调进迟到付款异常队列人工处置
ORDER_TTL_MINUTES = _env_int("ORDER_TTL_MINUTES", 120)
# 支付回调签名时间窗（审计 M-6，秒）：回调携带 timestamp 类字段时校验其
# 与服务端时间偏差，超窗拒绝防旧签名重放；渠道未携带时间字段时不拦截
# （靠签名+trade_no 唯一+已 paid 幂等防重放）
PAYMENT_CALLBACK_WINDOW_SECONDS = _env_int("PAYMENT_CALLBACK_WINDOW_SECONDS", 900)
# 应用层速率限制开关（默认开启；单进程内存限速，多副本部署请改用网关/WAF 限速）
RATE_LIMIT_ENABLED = os.getenv("RATE_LIMIT_ENABLED", "true").strip().lower() == "true"
# 内部接口防重放时间窗（批H2，秒）：签名时间戳偏差与 nonce 缓存时长
INTERNAL_REPLAY_WINDOW_SECONDS = _env_int("INTERNAL_REPLAY_WINDOW_SECONDS", 300)
# 租约续期上限（批H2 阻塞修复）：续期间隔必须小于 TTL（启动校验），
# 单租约最大总时长/最大续期次数任一超限拒绝续期并释放（防永久占槽）
LEASE_REFRESH_INTERVAL_SECONDS = _env_int("LEASE_REFRESH_INTERVAL_SECONDS", 60)
LEASE_MAX_LIFETIME_SECONDS = _env_int("LEASE_MAX_LIFETIME_SECONDS", 3600)
LEASE_MAX_REFRESH_COUNT = _env_int("LEASE_MAX_REFRESH_COUNT", 60)
# 支付回调 body 字节上限（批H2）：超限 413 拒绝+审计
PAYMENT_CALLBACK_MAX_BODY_BYTES = _env_int("PAYMENT_CALLBACK_MAX_BODY_BYTES", 16384)
# 扣费死信文件（批H3 M-4 重放）：与 litellm 插件同路径同卷；
# billing 侧重放/终释放接口读取此文件，compose 须把同一卷挂到两服务
DEDUCT_DEAD_LETTER_PATH = os.getenv(
    "DEDUCT_DEAD_LETTER_PATH", "/data/litellm/dt_deduct_dead_letter.jsonl").strip()
# 敞口公式数值（批H2，额度真预留延后期间）：
#   单用户最坏敞口 = max_concurrency(最高档) × MAX_SINGLE_REQUEST_OUTPUT_TOKENS
#                    × max(模型倍率)
#   最坏超额 = max(0, 单用户最坏敞口 - MIN_BALANCE_THRESHOLD_TOKENS)
# 守卫：单用户最坏敞口不得超过 MAX_EXPOSURE_TOKENS_PER_USER，超限启动
# 拒绝（先降并发、其次降单请求最大输出）；内部/沙箱口径，不扩大真实支付。
MIN_BALANCE_THRESHOLD_TOKENS = _env_int("MIN_BALANCE_THRESHOLD_TOKENS", 5000)
MAX_SINGLE_REQUEST_OUTPUT_TOKENS = _env_int("MAX_SINGLE_REQUEST_OUTPUT_TOKENS", 32000)
MAX_EXPOSURE_TOKENS_PER_USER = _env_int("MAX_EXPOSURE_TOKENS_PER_USER", 1000000)


def exposure_tokens_per_user() -> int:
    """单用户最坏敞口（加权 Token）：最高并发 × 单请求最大输出 × 最高倍率。"""
    max_conc = max(p.max_concurrency for p in TIER_POLICIES.values())
    max_mult = max(MODEL_MULTIPLIERS.values()) if MODEL_MULTIPLIERS else 1.0
    max_feat = max(FEATURE_MULTIPLIERS.values()) if FEATURE_MULTIPLIERS else 1.0
    return int(max_conc * MAX_SINGLE_REQUEST_OUTPUT_TOKENS * max_mult * max_feat)


def worst_overdraft_tokens() -> int:
    return max(0, exposure_tokens_per_user() - MIN_BALANCE_THRESHOLD_TOKENS)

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

# 批N3 管理配置页（仅 18081 管理面）：主密钥只经服务器 .env 注入、
# 与 DB 分离，DB 只存供应商 key 密文；未配置时管理配置接口 503
# fail-closed，配置为占位/弱值启动拒绝。备份/轮换见 docs/ADMIN-CONFIG.md，
# 主密钥丢失=密文不可恢复、须在管理页重填各供应商 key。
ADMIN_CONFIG_MASTER_KEY = os.getenv("ADMIN_CONFIG_MASTER_KEY", "").strip()
# 生成的 LiteLLM config 落点（与 litellm 共用卷，含明文 key、0600）；
# 为空=不生成文件（倍率仍生效，供应商映射待手改 config.yaml 重启）
ADMIN_CONFIG_LITELLM_PATH = os.getenv(
    "ADMIN_CONFIG_LITELLM_PATH", "/data/litellm/generated/config.generated.yaml").strip()
# LiteLLM 热重载端点（内网，POST 触发重读生成文件）；为空=降级为
# 「已生成、待重启 LiteLLM 生效」，不宣称热重载（文档降级口径）
ADMIN_CONFIG_RELOAD_URL = os.getenv("ADMIN_CONFIG_RELOAD_URL", "").strip()
# 测试连接/api_base 明文 http 与私网目标的显式 allowlist 主机名
# （逗号分隔，仅内网供应商时填；默认空=仅 https 公网，SSRF 防护）
ADMIN_CONFIG_TEST_ALLOW_HOSTS = {
    h.strip().lower()
    for h in os.getenv("ADMIN_CONFIG_TEST_ALLOW_HOSTS", "").split(",")
    if h.strip()
}
# 批N3 必修（小江审核）：api_base/测试连接端口白名单。默认仅 443；
# 内网供应商用非标端口时须在此显式登记（如 443,11434），不得放宽为任意端口。
ADMIN_CONFIG_ALLOWED_PORTS = {
    int(p.strip())
    for p in os.getenv("ADMIN_CONFIG_ALLOWED_PORTS", "443").split(",")
    if p.strip().isdigit() and 1 <= int(p.strip()) <= 65535
} or {443}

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


def payments_disabled() -> bool:
    """支付关闭模式（部署第一层）：PAYMENT_PROVIDER=disabled 时不建单、
    不续付；真实渠道回调仍验签，已验签成功回调不自动履约、入迟到
    队列人工处置（不得一刀切拒绝丢弃已支付事实）；双渠道商户参数
    可留空（服务器不放未启用渠道的假密钥），但留有占位/弱值时启动
    拒绝、验签恒 False（公开占位密钥可被伪造回调）；通用密钥与公网
    PUBLIC_BASE_URL 仍强制。写死仅限从未启用真实支付的部署：
    库中已有 epay/xunhu 订单时启动拒绝（main._assert_disabled_
    never_enabled）；真实支付开启后禁止切 disabled 关停，只能走
    方案 A PAYMENTS_ENABLED kill switch 或方案 B Caddy 封下单。"""
    return PAYMENT_PROVIDER == "disabled"


def mock_payments_allowed() -> bool:
    """mock 支付四重门：provider=mock + 显式开关 + PUBLIC_BASE_URL 本机
    + 无公网暴露面（SITE_ADDRESS/端口映射，审计 H-3）。"""
    return (
        PAYMENT_PROVIDER == "mock"
        and ALLOW_MOCK_PAYMENTS
        and is_localhost_url(PUBLIC_BASE_URL)
        and not public_exposure_reasons()
    )


def ip_in_cidrs(host: str, cidrs: str) -> bool:
    import ipaddress

    try:
        ip = ipaddress.ip_address((host or "").strip())
    except ValueError:
        return False
    for item in (cidrs or "").split(","):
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


def is_admin_ip_allowed(host: str) -> bool:
    """管理员来源 IP 白名单（审计 H-5）：以真实 IP（受信代理链解析）
    为准；配置 ADMIN_ALLOWED_CIDRS 时必须命中；未配置时仅回环/私网
    来源放行，公网来源一律拒绝（不再默认全放行）。"""
    if ADMIN_ALLOWED_CIDRS:
        return ip_in_cidrs(host, ADMIN_ALLOWED_CIDRS)
    import ipaddress

    try:
        ip = ipaddress.ip_address((host or "").strip())
    except ValueError:
        return False
    # 注意 ip.is_private 含文档网段（203.0.113.0/24 等），须显式 RFC1918/ULA
    return bool(ip.is_loopback or ip_in_cidrs(
        host, "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"))


def validate_runtime_config() -> None:
    """启动配置守卫：拒绝空/占位/弱密钥与不安全 mock 组合，失败则抛出 RuntimeError。"""
    errors: List[str] = []
    secrets_to_check = {
        "INTERNAL_API_SECRET": INTERNAL_API_SECRET,
        "ADMIN_API_KEY": ADMIN_API_KEY,
        "DEEPTUTOR_JWT_SECRET": DEEPTUTOR_JWT_SECRET,
        "LITELLM_MASTER_KEY": LITELLM_MASTER_KEY,
        "UPSTREAM_OPENAI_API_KEY": UPSTREAM_OPENAI_API_KEY,
    }
    channel_secrets = {
        "EPAY_KEY": EPAY_KEY,
        "XUNHU_APPID": XUNHU_APPID,
        "XUNHU_APPSECRET": XUNHU_APPSECRET,
    }
    if not payments_disabled():
        # 双渠道密钥全查（与所选渠道无关）；启用真实支付改回
        # epay/xunhu 后自动恢复全查。
        secrets_to_check.update(channel_secrets)
    else:
        # disabled 关闭期双渠道仍查：可留空，但不得留占位/弱值。
        # .env.example 的 your-* 是公开值，留存即可被任何人用占位
        # 密钥伪造已验签回调入迟到队列，故启动拒绝（验签亦恒 False）。
        for name, value in channel_secrets.items():
            val = (value or "").strip()
            if val and (is_placeholder_value(val) or len(val) < MIN_SECRET_LENGTH):
                errors.append(
                    f"{name} 在 disabled 关闭期仍为占位/弱值：渠道参数可留空，"
                    "但不得保留公开占位密钥（可被伪造回调验签）；"
                    "请清空该项或替换为真实强随机值后重启")
        for name, value in (("EPAY_PID", EPAY_PID),
                            ("XUNHU_API_URL", XUNHU_API_URL)):
            if is_placeholder_value(value or ""):
                errors.append(
                    f"{name} 在 disabled 关闭期仍为占位/示例值："
                    "请清空该项或替换为真实值后重启")
    for name, value in secrets_to_check.items():
        val = (value or "").strip()
        if not val:
            errors.append(f"{name} 未配置：请在 .env 中设置（可用 openssl rand -hex 32 生成）后重启")
        elif is_placeholder_value(val):
            errors.append(f"{name} 仍为占位/示例值：请替换为真实强随机值（openssl rand -hex 32）后重启")
        elif len(val) < MIN_SECRET_LENGTH:
            errors.append(f"{name} 长度不足 {MIN_SECRET_LENGTH} 个字符（当前 {len(val)}）：请换更长的强随机值后重启")

    _master = (ADMIN_CONFIG_MASTER_KEY or "").strip()
    if _master and (is_placeholder_value(_master) or len(_master) < 32):
        errors.append(
            "ADMIN_CONFIG_MASTER_KEY 为占位/弱值：管理配置主密钥须 >=32 "
            "字符强随机（openssl rand -hex 32），或留空禁用管理配置页")
    if ADMIN_CONFIG_RELOAD_URL and not ADMIN_CONFIG_RELOAD_URL.startswith(
            ("http://", "https://")):
        errors.append("ADMIN_CONFIG_RELOAD_URL 须为 http(s) URL 或留空")

    epay_url = (EPAY_API_URL or "").strip()
    if payments_disabled():
        # 关闭期 EPAY_API_URL 可留空，但占位/弱值同样启动拒绝
        if epay_url and (is_placeholder_value(epay_url)
                         or not epay_url.startswith(("http://", "https://"))
                         or len(epay_url) < MIN_SECRET_LENGTH):
            errors.append(
                "EPAY_API_URL 在 disabled 关闭期仍为占位/示例值："
                "请清空该项或替换为真实 http(s) URL 后重启")
    elif not epay_url:
        errors.append("EPAY_API_URL 未配置")
    elif is_placeholder_value(epay_url):
        errors.append("EPAY_API_URL 仍为占位/示例值")
    elif not epay_url.startswith(("http://", "https://")) or len(epay_url) < MIN_SECRET_LENGTH:
        errors.append(f"EPAY_API_URL 必须为 http(s) URL 且长度不少于 {MIN_SECRET_LENGTH} 个字符")

    if PAYMENT_PROVIDER not in ("mock", "epay", "xunhu", "disabled"):
        errors.append("PAYMENT_PROVIDER 必须显式设为 mock / epay / xunhu / disabled 之一")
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
    elif PAYMENT_PROVIDER == "disabled":
        if ALLOW_MOCK_PAYMENTS:
            errors.append("disabled 支付关闭模式必须设置 ALLOW_MOCK_PAYMENTS=false")
        if not PUBLIC_BASE_URL.startswith(("http://", "https://")) or is_localhost_url(PUBLIC_BASE_URL):
            errors.append("disabled 支付关闭模式要求 PUBLIC_BASE_URL 为可公网访问的 http(s) 地址")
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
    if LEASE_REFRESH_INTERVAL_SECONDS <= 0 or LEASE_REFRESH_INTERVAL_SECONDS >= LEASE_TTL_SECONDS:
        errors.append(
            f"LEASE_REFRESH_INTERVAL_SECONDS={LEASE_REFRESH_INTERVAL_SECONDS} 必须大于 0 且小于 "
            f"LEASE_TTL_SECONDS={LEASE_TTL_SECONDS}：请在 .env 中修正（如 60）后重启"
        )
    if LEASE_MAX_LIFETIME_SECONDS < LEASE_TTL_SECONDS:
        errors.append(
            f"LEASE_MAX_LIFETIME_SECONDS={LEASE_MAX_LIFETIME_SECONDS} 不得小于 "
            f"LEASE_TTL_SECONDS={LEASE_TTL_SECONDS}：请在 .env 中修正（如 3600）后重启"
        )
    if LEASE_MAX_REFRESH_COUNT < 1:
        errors.append("LEASE_MAX_REFRESH_COUNT 必须不少于 1：请在 .env 中修正（如 60）后重启")
    if not (0 <= SIGNUP_BONUS_TOKENS <= 10_000_000):
        errors.append(
            f"SIGNUP_BONUS_TOKENS={SIGNUP_BONUS_TOKENS} 必须在 0~10000000 之间"
            "（0=关闭注册赠送）：请在 .env 中修正后重启"
        )
    if REGISTRATION_ENABLED:
        # 批N1 fail-closed：开启注册须邀请码/上游建号/SMTP 齐全，
        # 缺任一拒绝启动，防半成品入口或无验证发赠送
        if not REGISTRATION_INVITE_CODES:
            errors.append("REGISTRATION_ENABLED=true 须配置 REGISTRATION_INVITE_CODES（邀请制）")
        if not DEEPTUTOR_INTERNAL_URL.startswith(("http://", "https://")):
            errors.append("REGISTRATION_ENABLED=true 须配置 DEEPTUTOR_INTERNAL_URL（上游建号地址）")
        if len(DEEPTUTOR_ADMIN_TOKEN) < 16:
            errors.append("REGISTRATION_ENABLED=true 须配置 DEEPTUTOR_ADMIN_TOKEN（管理员服务账号令牌，>=16 字符）")
        if not SMTP_HOST or not SMTP_FROM:
            errors.append("REGISTRATION_ENABLED=true 须配置 SMTP_HOST/SMTP_FROM（邮箱验证）")
        if not REGISTRATION_REAL_IP_VERIFIED:
            errors.append("REGISTRATION_ENABLED=true 须先完成真实 IP 信任链核查（PREDEPLOY 5.2 判定+伪造头5项存档）并设 REGISTRATION_REAL_IP_VERIFIED=true；真实 IP 未闭环不得开启注册")
    if not (1 <= SIGNUP_BONUS_EXPIRE_DAYS <= 365):
        errors.append("SIGNUP_BONUS_EXPIRE_DAYS 必须在 1~365 之间")
    if SIGNUP_BONUS_DAILY_CAP_TOKENS <= 0 or not (1 <= SIGNUP_BONUS_TOTAL_CAP_TOKENS <= 5_000_000):
        errors.append("赠送池上限须为正且总盘不得超过 500 万硬上限（0=不限已废止）：SIGNUP_BONUS_DAILY_CAP_TOKENS/SIGNUP_BONUS_TOTAL_CAP_TOKENS")
    if REGISTRATION_MAX_PER_HOUR < 1:
        errors.append("REGISTRATION_MAX_PER_HOUR 必须 >= 1")
    _q = [STORAGE_QUOTA_MB[t] for t in ("free", "pro", "max")]
    if any(v <= 0 for v in _q) or _q != sorted(_q):
        errors.append("存储配额 STORAGE_QUOTA_FREE/PRO/MAX_MB 必须为正且单调递增（默认 100/1024/5120）")
    _f = [STORAGE_MAX_FILES[t] for t in ("free", "pro", "max")]
    if any(v <= 0 for v in _f) or _f != sorted(_f):
        errors.append("文件数上限 STORAGE_MAX_FILES_FREE/PRO/MAX 必须为正且单调递增")
    if not (1 <= STORAGE_GRACE_DAYS <= 365):
        errors.append("STORAGE_GRACE_DAYS 必须在 1~365 之间（默认 30）")
    if not (50 <= STORAGE_DISK_GATE_PERCENT <= 99):
        errors.append("STORAGE_DISK_GATE_PERCENT 必须在 50~99 之间（默认 80）")
    if STORAGE_EMBEDDING_BYTES_PER_TOKEN < 1:
        errors.append("STORAGE_EMBEDDING_BYTES_PER_TOKEN 必须 >= 1")
    if not (1 <= ORDER_TTL_MINUTES <= 1440):
        errors.append(f"ORDER_TTL_MINUTES={ORDER_TTL_MINUTES} 必须在 1~1440 分钟之间：请在 .env 中修正（如 120）后重启")

    if not (30 <= INTERNAL_REPLAY_WINDOW_SECONDS <= 3600):
        errors.append(f"INTERNAL_REPLAY_WINDOW_SECONDS={INTERNAL_REPLAY_WINDOW_SECONDS} 必须在 30~3600 秒之间：请在 .env 中修正（如 300）后重启")
    if not (1024 <= PAYMENT_CALLBACK_MAX_BODY_BYTES <= 1048576):
        errors.append(f"PAYMENT_CALLBACK_MAX_BODY_BYTES={PAYMENT_CALLBACK_MAX_BODY_BYTES} 必须在 1024~1048576 之间：请在 .env 中修正（如 16384）后重启")
    if MIN_BALANCE_THRESHOLD_TOKENS < 0 or MAX_SINGLE_REQUEST_OUTPUT_TOKENS <= 0 or MAX_EXPOSURE_TOKENS_PER_USER <= 0:
        errors.append("敞口数值必须为正：请修正 MIN_BALANCE_THRESHOLD_TOKENS/MAX_SINGLE_REQUEST_OUTPUT_TOKENS/MAX_EXPOSURE_TOKENS_PER_USER 后重启")
    elif exposure_tokens_per_user() > MAX_EXPOSURE_TOKENS_PER_USER:
        errors.append(
            f"单用户最坏敞口 {exposure_tokens_per_user()} 加权 Token 超过上限 "
            f"MAX_EXPOSURE_TOKENS_PER_USER={MAX_EXPOSURE_TOKENS_PER_USER}："
            "先降最高档并发、其次降 MAX_SINGLE_REQUEST_OUTPUT_TOKENS，"
            "仍超限则阻断扩围并告警，恢复后人工确认再放开"
        )
    # 管理口真实 IP（H-5）：公网可达部署必须显式配置管理员白名单
    if public_exposure_reasons() and not ADMIN_ALLOWED_CIDRS:
        errors.append("公网可达部署必须配置 ADMIN_ALLOWED_CIDRS 管理员来源白名单（审计 H-5）：请在 .env 中设置（如 127.0.0.1/32）后重启")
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


def calc_charge(model: str, total_tokens: int, feature: Optional[str] = None):
    """返回 (weighted, feature, feature_multiplier, min_charge_applied)。

    未登记模型/功能一律拒绝（fail-closed）；feature 缺失按 chat 登记口径
    （旧调用方/存量死信无标签，倍率 1.0、无最低消费）。最低消费按
    weighted tokens 兜底：max(模型×功能加权, 功能最低消费, 1)。"""
    feat = (feature or "chat").strip().lower() or "chat"
    if model not in MODEL_MULTIPLIERS and feat != "embedding":
        raise ValueError(f"未登记计费倍率的模型: {model}")
    # embedding 例外（批N2）：上游向量模型名不在 tutor-* 目录内，
    # 按倍率 1.0 计入额度（成本可见、防免费滥用），模型名原样入账；
    # 其余功能未登记模型仍 fail-closed。
    if feat not in FEATURE_MULTIPLIERS:
        raise ValueError(f"未登记功能标签: {feature}")
    fmult = FEATURE_MULTIPLIERS[feat]
    raw = int(round(total_tokens * MODEL_MULTIPLIERS.get(model, 1.0) * fmult))
    minimum = FEATURE_MIN_TOKENS.get(feat, 0)
    weighted = max(1, raw, minimum)
    return weighted, feat, fmult, bool(minimum and raw < minimum)


def calc_weighted_tokens(model: str, total_tokens: int,
                         feature: Optional[str] = None) -> int:
    return calc_charge(model, total_tokens, feature)[0]
