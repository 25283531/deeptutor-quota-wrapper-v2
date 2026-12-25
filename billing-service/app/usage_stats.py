"""批3 用量统计（P0-3）：TokenLedger usage 行按模型/功能/用户/时间聚合。

口径：
- 只统计 entry_type='usage' 行（退款冲销/debt 等非用量行不计入调用量）；
- 功能维度用批2 feature 快照列，历史 NULL/空归 'legacy' 桶，不伪造；
- 模型为空归 'unknown'；时间桶按 UTC 日聚合，week 为 ISO 周（周一为桶首）；
- 聚合走 SQL GROUP BY 复用既有索引（entry_type+created_at / user+created_at）
  与批3 复合索引（entry_type+model/feature+created_at），不全表拉行到内存；
- 占比以 weighted_tokens 为主口径，同时给 calls_share。
"""

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import case, func

from .database import TokenLedger

MAX_DAYS = 90
MAX_TOP_USERS = 100
GRANULARITIES = ("day", "week")


def _bucket(calls, total, weighted, prompt, completion, min_hits):
    return {
        "calls": int(calls or 0),
        "total_tokens": int(total or 0),
        "weighted_tokens": int(weighted or 0),
        "prompt_tokens": int(prompt or 0),
        "completion_tokens": int(completion or 0),
        "min_charge_hits": int(min_hits or 0),
    }


def _finish(rows, totals):
    total_weighted = totals["weighted_tokens"] or 1
    total_calls = totals["calls"] or 1
    for b in rows:
        b["weighted_share"] = round(b["weighted_tokens"] / total_weighted, 4)
        b["calls_share"] = round(b["calls"] / total_calls, 4)
        b["avg_weighted_per_call"] = (
            round(b["weighted_tokens"] / b["calls"], 1) if b["calls"] else 0)
        b["min_charge_hit_rate"] = (
            round(b["min_charge_hits"] / b["calls"], 4) if b["calls"] else 0)
    return rows


def usage_stats(db, days=7, granularity="day", top_users=20,
                user_id=None, model=None, feature=None, now=None):
    """返回 totals + by_model/by_feature/by_user/by_time 聚合。

    参数由接口层 Query 约束；这里再做防御性钳制，非法粒度抛 ValueError。
    """
    if granularity not in GRANULARITIES:
        raise ValueError(f"granularity must be one of {GRANULARITIES}")
    days = max(1, min(int(days or 7), MAX_DAYS))
    top_users = max(1, min(int(top_users or 20), MAX_TOP_USERS))
    end = now or datetime.now(timezone.utc)
    start = end - timedelta(days=days)

    filters = [TokenLedger.entry_type == "usage",
               TokenLedger.created_at >= start,
               TokenLedger.created_at <= end]
    if user_id:
        filters.append(TokenLedger.user_id == user_id)
    if model:
        filters.append(TokenLedger.model == model)
    if feature:
        if feature == "legacy":
            filters.append((TokenLedger.feature.is_(None))
                           | (TokenLedger.feature == ""))
        else:
            filters.append(TokenLedger.feature == feature)

    agg = (
        func.count(TokenLedger.id),
        func.coalesce(func.sum(TokenLedger.total_tokens), 0),
        func.coalesce(func.sum(TokenLedger.weighted_tokens), 0),
        func.coalesce(func.sum(TokenLedger.prompt_tokens), 0),
        func.coalesce(func.sum(TokenLedger.completion_tokens), 0),
        func.coalesce(func.sum(case(
            (TokenLedger.min_charge_applied.is_(True), 1), else_=0)), 0),
    )

    totals_row = db.query(*agg, func.count(func.distinct(TokenLedger.user_id))) \
        .filter(*filters).one()
    totals = _bucket(*totals_row[:6])
    totals["distinct_users"] = int(totals_row[6] or 0)
    totals["avg_weighted_per_call"] = (
        round(totals["weighted_tokens"] / totals["calls"], 1)
        if totals["calls"] else 0)

    def grouped(dim, key_name, fallback, limit=None):
        rows = db.query(dim, *agg).filter(*filters) \
            .group_by(dim).order_by(agg[2].desc(), dim.asc())
        if limit:
            rows = rows.limit(limit)
        out = []
        for row in rows.all():
            b = _bucket(*row[1:])
            b[key_name] = row[0] or fallback
            out.append(b)
        return _finish(out, totals)

    by_model = grouped(TokenLedger.model, "model", "unknown")
    by_feature = grouped(
        case((TokenLedger.feature.is_(None) | (TokenLedger.feature == ""),
              "legacy"), else_=TokenLedger.feature),
        "feature", "legacy")
    by_user = grouped(TokenLedger.user_id, "user_id", "unknown",
                      limit=top_users)

    # 时间桶：SQL 按 UTC 日聚合；week 在内存把日桶滚到 ISO 周一，
    # 避免方言相关的周截断函数。Postgres 的 date(timestamptz) 按会话
    # 时区取日，非 UTC 会话会把 UTC 日边界附近的记录错位到相邻日，
    # 故先 timezone('UTC', created_at) 转 UTC 墙钟再取日；SQLite 存
    # naive UTC，直接 date() 即 UTC 日。
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        day_dim = func.date(func.timezone("UTC", TokenLedger.created_at))
    else:
        day_dim = func.date(TokenLedger.created_at)
    daily = db.query(day_dim, *agg).filter(*filters) \
        .group_by(day_dim).order_by(day_dim.asc()).all()
    buckets = {}
    for row in daily:
        raw = row[0]
        day = raw if isinstance(raw, date) else date.fromisoformat(str(raw)[:10])
        bucket_start = day - timedelta(days=day.weekday()) \
            if granularity == "week" else day
        b = buckets.setdefault(bucket_start.isoformat(), _bucket(0, 0, 0, 0, 0, 0))
        add = _bucket(*row[1:])
        for k in b:
            b[k] += add[k]
    by_time = []
    for key in sorted(buckets):
        b = buckets[key]
        b["bucket"] = key
        by_time.append(b)
    _finish(by_time, totals)

    return {
        "days": days,
        "granularity": granularity,
        "timezone": "UTC",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "filters": {"user_id": user_id, "model": model, "feature": feature},
        "totals": totals,
        "by_model": by_model,
        "by_feature": by_feature,
        "by_user": by_user,
        "by_time": by_time,
    }
