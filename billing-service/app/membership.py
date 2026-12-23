"""会员等级状态机：到期归一、续费顺延、升级保留剩余时长、降级购买不降级。

所有函数为纯函数，便于单测；数据库读写由 main.py 负责。
"""

from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from .config import TIER_POLICIES, ProductSKU, get_tier_policy

# 等级序号：用于比较升级 / 同等级续费 / 低等级购买
TIER_RANK = {name: policy.rank for name, policy in TIER_POLICIES.items()}


def tier_rank(tier: Optional[str]) -> int:
    return TIER_RANK.get((tier or "free").strip().lower(), -1)


def ensure_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def normalize_tier(
    tier: Optional[str],
    expires_at: Optional[datetime],
    now: Optional[datetime] = None,
) -> Tuple[str, Optional[datetime]]:
    """归一当前等级：未知等级、付费等级缺少到期时间或已到期 → free。"""
    now = ensure_utc(now) or now_utc()
    current = (tier or "free").strip().lower()
    if current not in TIER_POLICIES or current == "free":
        return "free", None
    exp = ensure_utc(expires_at)
    if exp is None or exp <= now:
        return "free", None
    return current, exp


def tier_changed(tier: Optional[str], expires_at: Optional[datetime],
                 normalized_tier: str, normalized_expires_at: Optional[datetime]) -> bool:
    """比较归一前后是否变化（兼容 SQLite 回读 naive datetime）。"""
    if (tier or "free") != normalized_tier:
        return True
    return ensure_utc(expires_at) != ensure_utc(normalized_expires_at)


def apply_tier_entitlement(
    current_tier: Optional[str],
    current_expires_at: Optional[datetime],
    sku: ProductSKU,
    now: Optional[datetime] = None,
) -> Tuple[str, Optional[datetime]]:
    """计算购买 SKU 后的 (tier, tier_expires_at)。

    规则：
    - 加油包/非会员商品：等级与到期时间不变（仅加 Token 余额）
    - 先将当前等级归一（过期/缺到期时间 → free）
    - 当前为 free 或目标等级更高：立即生效；若当前付费等级仍在有效期内，
      以原到期时间为基准顺延 tier_days（升级保留剩余天数）
    - 同等级续费：从原到期时间顺延 tier_days（已过期则从当前时间起算）
    - 购买低等级（当前为更高等级且未到期）：保留当前等级与到期时间，不降级、不缩短
    """
    now = ensure_utc(now) or now_utc()
    cur_tier, cur_exp = normalize_tier(current_tier, current_expires_at, now)

    target = sku.upgrade_tier
    if not target or sku.tier_days <= 0:
        return cur_tier, cur_exp

    target = target.strip().lower()
    if target not in TIER_POLICIES or target == "free":
        raise ValueError(f"未知会员等级: {sku.upgrade_tier}")
    if tier_rank(target) > tier_rank("max"):
        raise ValueError(f"未知会员等级: {sku.upgrade_tier}")

    cur_rank = tier_rank(cur_tier)
    target_rank = tier_rank(target)

    if cur_rank > 0 and target_rank > cur_rank:
        # 升级：立即生效，保留当前剩余时长（以较高者作为顺延基准）
        base = cur_exp if cur_exp and cur_exp > now else now
        return target, base + timedelta(days=sku.tier_days)

    if cur_rank > 0 and target_rank == cur_rank:
        # 同等级续费：顺延
        base = cur_exp if cur_exp and cur_exp > now else now
        return cur_tier, base + timedelta(days=sku.tier_days)

    if cur_rank > 0 and target_rank < cur_rank:
        # 降级购买：保留更高等级与有效期，权益不丢失
        return cur_tier, cur_exp

    # 当前 free（或已过期归一为 free）：从当前时间起算
    return target, now + timedelta(days=sku.tier_days)


def describe_tier_status(
    tier: Optional[str],
    expires_at: Optional[datetime],
    now: Optional[datetime] = None,
) -> str:
    """返回 active / expired / free，用于 API 与前端状态展示。"""
    now = ensure_utc(now) or now_utc()
    current = (tier or "free").strip().lower()
    if current == "free" or current not in TIER_POLICIES:
        return "free"
    exp = ensure_utc(expires_at)
    if exp is None or exp <= now:
        return "expired"
    return "active"
