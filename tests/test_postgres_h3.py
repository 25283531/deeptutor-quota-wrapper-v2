"""Postgres 真组件（批H3 M-8）：索引补齐迁移幂等 + 并发履约 CAS + nonce 唯一。

仅 DT_PG_TEST_URL 配置时运行；CI 未配置跳过，不宣称已验证。
"""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

PG_URL = os.getenv("DT_PG_TEST_URL", "")
pytestmark = pytest.mark.skipif(not PG_URL, reason="DT_PG_TEST_URL 未配置，Postgres 未验证")


def test_postgres_h3_indexes_concurrent_fulfill_nonce():
    from app import main
    from app.database import Base, InternalNonce, PaymentOrder, UserQuota, migrate_db

    engine = create_engine(PG_URL, future=True)
    Base.metadata.drop_all(engine)
    migrate_db(engine)
    migrate_db(engine)  # 幂等
    with engine.connect() as conn:
        names = {r[0] for r in conn.execute(text(
            "SELECT indexname FROM pg_indexes WHERE schemaname='public'")).fetchall()}
    for idx in ("ix_payment_orders_user_created", "ix_payment_orders_status_expire",
                "ix_token_ledger_user_created", "ix_entitlement_user_status",
                "ix_audit_actor_created", "ix_internal_nonce_expires"):
        assert idx in names, idx

    Session = sessionmaker(bind=engine, autoflush=False)
    s = Session()
    s.add(PaymentOrder(order_no="PG-H3-1", user_id="u-pg-h3", sku_id="pro_monthly",
                       title="t", amount_fen=1990, provider="epay", status="pending",
                       expire_at=datetime.now(timezone.utc) + timedelta(hours=1),
                       pricing_version="v1", grant_tokens=1000, snapshot_tier="pro",
                       snapshot_tier_days=30, late_payment_status="none",
                       callback_count=0))
    s.commit(); s.close()

    def run(_):
        sess = Session()
        try:
            return main.fulfill_order_idempotent(sess, "PG-H3-1", trade_no="T-PG-H3",
                                                 paid_amount_fen=1990)
        finally:
            sess.close()

    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(run, range(6)))
    s = Session(); s.expire_all()
    user = s.query(UserQuota).filter_by(user_id="u-pg-h3").first()
    assert user.token_balance == 50_000 + 1000  # 并发只发一次

    exp = datetime.now(timezone.utc) + timedelta(minutes=5)
    s.add(InternalNonce(nonce="pg-nonce-1", expires_at=exp)); s.commit()
    with pytest.raises(Exception):
        s.add(InternalNonce(nonce="pg-nonce-1", expires_at=exp)); s.commit()
    s.rollback(); s.close()
    engine.dispose()
