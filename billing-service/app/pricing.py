"""价格版本：当前 config 目录播种为版本行，调价（config 变更）自动生成新版本。

订单建单时写入当前 pricing_version 与 SKU 快照，履约以订单快照为准；
账本扣费时写入当时版本与倍率快照。历史数据标 legacy，不伪造回填。
"""

import json
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import config as cfg
from .database import PricingVersion

LEGACY_VERSION = "legacy"


def current_snapshot() -> dict:
    """当前 config 的价格快照（SKU 价格/发放/等级/天数 + 模型倍率）。"""
    return {
        "skus": {
            sku_id: {
                "title": sku.title,
                "price_fen": sku.price_fen,
                "grant_tokens": sku.grant_tokens,
                "upgrade_tier": sku.upgrade_tier,
                "tier_days": sku.tier_days,
            }
            for sku_id, sku in sorted(cfg.PRODUCT_SKUS.items())
        },
        "model_multipliers": dict(sorted(cfg.MODEL_MULTIPLIERS.items())),
        # 批2：功能倍率/最低消费入快照，调倍率生成新版本，历史不改
        "feature_multipliers": dict(sorted(cfg.FEATURE_MULTIPLIERS.items())),
        "feature_min_tokens": dict(sorted(cfg.FEATURE_MIN_TOKENS.items())),
    }


def _snapshot_json(snapshot: dict) -> str:
    return json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _version_number(version: Optional[str]) -> int:
    if version and version.startswith("v") and version[1:].isdigit():
        return int(version[1:])
    return -1  # legacy 等非 vN 版本排在所有 vN 之前


def latest_pricing_version(db: Session) -> Optional[PricingVersion]:
    # 版本号必须数值排序：字符串排序下同 effective_at 的 v9 > v10 会选错
    rows = db.query(PricingVersion).all()
    if not rows:
        return None
    return max(
        rows,
        key=lambda r: (r.effective_at, _version_number(r.version)),
    )


def ensure_pricing_version(db: Session, now: Optional[datetime] = None,
                           snapshot: Optional[dict] = None) -> PricingVersion:
    """返回与当前 config 一致的价格版本；不一致则新增版本行（v1、v2、…）。

    不提交事务，由调用方决定提交时机。旧版本行永不修改/删除。
    snapshot 显式传入时按该快照播种（管理页倍率须 commit 后才应用
    到进程，价格版本行先按待保存倍率生成、与落库配置同事务提交）。
    """
    if snapshot is None:
        snapshot = current_snapshot()
    snapshot_json = _snapshot_json(snapshot)
    latest = latest_pricing_version(db)
    if latest is not None and latest.snapshot_json == snapshot_json:
        return latest
    # 版本号按已有 vN 最大值递增，避免与历史版本冲突
    max_n = 0
    for (version,) in db.query(PricingVersion.version).all():
        if version and version.startswith("v") and version[1:].isdigit():
            max_n = max(max_n, int(version[1:]))
    row = PricingVersion(
        version=f"v{max_n + 1}",
        effective_at=now or datetime.now(timezone.utc),
        snapshot_json=snapshot_json,
    )
    try:
        # 并发首扣/建单可能同时播种同一版本：savepoint 冲突后重读胜出者
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        latest = latest_pricing_version(db)
        if latest is not None and latest.snapshot_json == snapshot_json:
            return latest
        return ensure_pricing_version(db, now, snapshot=snapshot)
    return row
