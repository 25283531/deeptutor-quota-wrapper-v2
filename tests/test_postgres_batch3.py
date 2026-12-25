"""Postgres 真组件（批3 阻塞）：usage_stats 时间桶 UTC 日不随会话时区错位。

PG 的 date(timestamptz) 按会话时区取日；usage_stats 须用
date(timezone('UTC', created_at))，非 UTC 会话下 UTC 日边界附近的
记录仍归入其 UTC 日。仅 DT_PG_TEST_URL 配置时运行（本地 embedded
PG）；CI 未配置跳过，不宣称已验证。
"""

import os
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

PG_URL = os.getenv("DT_PG_TEST_URL", "")
pytestmark = pytest.mark.skipif(not PG_URL, reason="DT_PG_TEST_URL 未配置，Postgres 未验证")

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)


def test_postgres_usage_stats_utc_day_buckets_ignore_session_timezone():
    from app.database import Base, TokenLedger, migrate_db
    from app.usage_stats import usage_stats

    engine = create_engine(PG_URL, future=True)
    Base.metadata.drop_all(engine)
    migrate_db(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    s = Session()
    # UTC 日边界两侧：上海（UTC+8）会把 23:30Z 推到次日，
    # 纽约（UTC-5）会把 01:30Z 拉回前日；UTC 口径两者同属 12-25。
    rows = [
        ("pg-tz-1", datetime(2026, 12, 25, 1, 30, tzinfo=timezone.utc), 100),
        ("pg-tz-2", datetime(2026, 12, 25, 23, 30, tzinfo=timezone.utc), 200),
        ("pg-tz-3", datetime(2026, 12, 26, 0, 30, tzinfo=timezone.utc), 400),
    ]
    for request_id, created_at, weighted in rows:
        s.add(TokenLedger(
            user_id="u-pg-tz", model="tutor-fast", feature="chat",
            total_tokens=weighted, weighted_tokens=weighted,
            entry_type="usage", request_id=request_id, created_at=created_at))
    s.commit()

    for session_tz in ("Asia/Shanghai", "America/New_York", "UTC"):
        s.connection().execute(text(f"SET TIME ZONE '{session_tz}'"))
        out = usage_stats(s, days=30, granularity="day", now=NOW)
        buckets = {r["bucket"]: r for r in out["by_time"]}
        assert buckets["2026-12-25"]["calls"] == 2, session_tz
        assert buckets["2026-12-25"]["weighted_tokens"] == 300, session_tz
        assert buckets["2026-12-26"]["calls"] == 1, session_tz
        assert buckets["2026-12-26"]["weighted_tokens"] == 400, session_tz
        assert "2026-12-24" not in buckets, session_tz
        # ISO 周桶（2026-12-21 周一）同样不受会话时区影响
        week = usage_stats(s, days=30, granularity="week", now=NOW)
        wbuckets = {r["bucket"]: r for r in week["by_time"]}
        assert wbuckets["2026-12-21"]["calls"] == 3, session_tz
    s.close()
    engine.dispose()
