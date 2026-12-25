"""Entitlement 账本重放与等级重算。

等级真相源为 entitlement_events 中未冲销的发放事件（grant/deferred/baseline/manual），
按发生顺序重放得到时间线分段，再投影到 user_quotas.tier/tier_expires_at 与各事件的
starts_at/expires_at/status。重放规则与既有会员状态机一致，并补齐延后权益：

- free 时购买：立即生效，时长 tier_days。
- 同等级续费：从原到期时间顺延（排队中的后续分段整体后移）。
- 升级（低→高）：立即切换，保留剩余时长（新到期 = 原到期 + tier_days）。
- 低等级购买（高等级有效期内）：不降级，权益排队到现有时间线末尾接续生效
  （事件类型 deferred，状态 queued；到期接续后转 active）。
- 退款冲销：事件标 reversed 后整体重放，等级回落到剩余事件决定的等级
  （如 max 退款后排队中的 pro 提前生效；无剩余事件则 free）。
"""

from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from sqlalchemy.orm import Session

from .database import EntitlementEvent, UserQuota
from .membership import ensure_utc, normalize_tier, tier_rank

GRANT_EVENT_TYPES = ("grant", "deferred", "baseline", "manual")


def _event_time(event: EntitlementEvent) -> datetime:
    return ensure_utc(event.created_at) or datetime.now(timezone.utc)


def _event_duration(event: EntitlementEvent) -> timedelta:
    if event.event_type == "baseline":
        # baseline 时长固化不可变：锚定 created_at→expires_at（固化时刻的剩余时长），
        # 不用 starts_at/expires_at 窗口差，避免重放回写窗口后逐次延长到期
        created, end = ensure_utc(event.created_at), ensure_utc(event.expires_at)
        if created and end and end > created:
            return end - created
        return timedelta(0)
    if event.tier_days and event.tier_days > 0:
        return timedelta(days=event.tier_days)
    start, end = ensure_utc(event.starts_at), ensure_utc(event.expires_at)
    if start and end and end > start:
        return end - start
    return timedelta(0)


class _Segment:
    __slots__ = ("event", "tier", "start", "end")

    def __init__(self, event, tier, start, end):
        self.event = event
        self.tier = tier
        self.start = start
        self.end = end


def _replay(events: List[EntitlementEvent]) -> List[_Segment]:
    """按事件顺序重放，返回不重叠的时间线分段（每段对应一个发放事件）。"""
    segments: List[_Segment] = []
    for event in events:
        if not event.tier or tier_rank(event.tier) <= 0:
            continue
        duration = _event_duration(event)
        if duration <= timedelta(0):
            continue
        at = _event_time(event)
        # 事件发生时覆盖它的分段（时间线不重叠，至多一段）
        covering = next((s for s in segments if s.start <= at < s.end), None)
        if covering is None:
            # 无有效等级：从事件时刻起算；若已有未来排队分段则排在其后
            future = [s for s in segments if s.end > at]
            start = max([s.end for s in future], default=at)
            segments.append(_Segment(event, event.tier, start, start + duration))
            continue
        cur_rank, new_rank = tier_rank(covering.tier), tier_rank(event.tier)
        if new_rank == cur_rank:
            # 同档续费：顺延当前分段，后续排队分段整体后移
            covering.end += duration
            for seg in segments:
                if seg is not covering and seg.start >= covering.start and seg.event is not event:
                    if seg.start >= covering.end - duration:
                        seg.start += duration
                        seg.end += duration
            segments.append(_Segment(event, event.tier, covering.end - duration, covering.end))
            # 续费事件分段与原分段合并展示：事件窗口为顺延的那一段
            continue
        if new_rank > cur_rank:
            # 升级：立即切换并保留剩余时长（到期 = 原到期 + 新时长），后续排队后移
            old_end = covering.end
            covering.tier = event.tier
            covering.end = old_end + duration
            for seg in segments:
                if seg is not covering and seg.start >= old_end:
                    seg.start += duration
                    seg.end += duration
            segments.append(_Segment(event, event.tier, at, covering.end))
            continue
        # 低等级购买：排队到时间线末尾接续
        start = max(s.end for s in segments)
        segments.append(_Segment(event, event.tier, start, start + duration))
    return segments


def grant_events(db: Session, user_id: str) -> List[EntitlementEvent]:
    return (
        db.query(EntitlementEvent)
        .filter(
            EntitlementEvent.user_id == user_id,
            EntitlementEvent.event_type.in_(GRANT_EVENT_TYPES),
            EntitlementEvent.status != "reversed",
            EntitlementEvent.status != "superseded",
        )
        .order_by(EntitlementEvent.created_at.asc(), EntitlementEvent.id.asc())
        .all()
    )


def has_entitlement_events(db: Session, user_id: str) -> bool:
    return (
        db.query(EntitlementEvent.id)
        .filter(
            EntitlementEvent.user_id == user_id,
            EntitlementEvent.event_type.in_(GRANT_EVENT_TYPES),
        )
        .first()
        is not None
    )


def ensure_baseline_event(db: Session, user: UserQuota, now: datetime) -> None:
    """首次写权益事件前，把既有有效等级（历史/管理员直设）固化为 baseline 事件。

    已有发放事件时不重复固化；free/已过期不固化。baseline 只确证“当前等级到
    tier_expires_at 为止”，不伪造来源订单与价格版本（pricing_version='legacy'）。
    """
    if has_entitlement_events(db, user.user_id):
        return
    tier, exp = normalize_tier(user.tier, user.tier_expires_at, now)
    if tier == "free" or exp is None:
        return
    db.add(
        EntitlementEvent(
            user_id=user.user_id,
            order_no=None,
            event_type="baseline",
            tier=tier,
            tier_days=0,
            grant_tokens=0,
            pricing_version="legacy",
            starts_at=now,
            expires_at=exp,
            status="active",
            source_key=f"baseline:{user.user_id}:{exp.isoformat()}",
            detail="pre-existing tier固化",
            created_at=now,
        )
    )
    db.flush()


def recompute_entitlements(
    db: Session, user: UserQuota, now: Optional[datetime] = None
) -> Tuple[str, Optional[datetime]]:
    """重放发放事件，投影事件窗口/状态与 user 当前等级。不提交事务。"""
    now = ensure_utc(now) or datetime.now(timezone.utc)
    events = grant_events(db, user.user_id)
    segments = _replay(events)
    seg_by_event = {}
    for seg in segments:
        seg_by_event.setdefault(id(seg.event), []).append(seg)

    for event in events:
        segs = seg_by_event.get(id(event))
        if not segs:
            continue
        # 同档续费/升级时事件窗口取其自身分段；被合并的原分段窗口由其事件保留
        seg = segs[-1]
        old_status = event.status
        if event.event_type != "baseline":
            # baseline 窗口是固化事实，重放不回写（续费/升级合并分段只投影到
            # user 与新事件），否则下一次重放会把合并后时长当 baseline 时长再延长
            event.starts_at = seg.start
            event.expires_at = seg.end
        if seg.end <= now:
            event.status = "expired"
        elif seg.start > now:
            event.status = "queued"
        else:
            event.status = "active"
        if old_status == "queued" and event.status == "active":
            _append_transition(db, event, "consume", now)
        elif old_status == "active" and event.status == "expired":
            _append_transition(db, event, "expire", now)
        elif old_status == "queued" and event.status == "expired":
            # 批H3：排队窗口整体已过期（从未 consume 接续）直接 expired，
            # 不激活、记 expire 留痕（source_key 唯一防重复）
            _append_transition(db, event, "expire", now)

    current = next((s for s in segments if s.start <= now < s.end), None)
    if current is None:
        user.tier, user.tier_expires_at = "free", None
    else:
        user.tier, user.tier_expires_at = current.tier, current.end
    return user.tier, ensure_utc(user.tier_expires_at)


def _append_transition(db: Session, event: EntitlementEvent, kind: str, now: datetime) -> None:
    source_key = f"{kind}:{event.id}"
    exists = (
        db.query(EntitlementEvent.id)
        .filter(EntitlementEvent.source_key == source_key)
        .first()
    )
    if exists:
        return
    db.add(
        EntitlementEvent(
            user_id=event.user_id,
            order_no=event.order_no,
            event_type=kind,
            tier=event.tier,
            tier_days=event.tier_days,
            grant_tokens=0,
            pricing_version=event.pricing_version,
            starts_at=event.starts_at,
            expires_at=event.expires_at,
            status=event.status,
            source_key=source_key,
            detail=f"event {event.id} {kind}",
            created_at=now,
        )
    )
