"""Postgres 真组件验证（H1）：迁移幂等、trade_no 唯一、迟到队列、履约/退款。

仅当环境变量 DT_PG_TEST_URL 指向可写 Postgres 时运行（如本地 embedded PG）；
CI 未配置时跳过，不宣称已验证。运行示例：
  DT_PG_TEST_URL=postgresql://... pytest tests/test_postgres_h1.py
"""

import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

PG_URL = os.getenv("DT_PG_TEST_URL", "")
pytestmark = pytest.mark.skipif(not PG_URL, reason="DT_PG_TEST_URL 未配置，Postgres 未验证")


def test_postgres_migration_and_payment_flow():
    from app import main
    from app.database import Base, PaymentOrder, UserQuota, migrate_db

    engine = create_engine(PG_URL, future=True)
    Base.metadata.drop_all(engine)
    # 先建旧结构 payment_orders（无 H1 列/索引）并塞重复 trade_no
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE payment_orders (order_no VARCHAR(64) PRIMARY KEY, "
            "user_id VARCHAR(128), sku_id VARCHAR(64), title VARCHAR(128), "
            "amount_fen INTEGER, provider VARCHAR(32), status VARCHAR(24), "
            "trade_no VARCHAR(128), created_at TIMESTAMPTZ, paid_at TIMESTAMPTZ)"))
        for no, created in [("PG-OLD-1", "2026-01-01"), ("PG-OLD-2", "2026-01-02")]:
            conn.execute(text(
                "INSERT INTO payment_orders VALUES (:no,'u-pg','pro_monthly','t',1990,"
                "'epay','paid','T-PG-DUP',:c,NULL)"), {"no": no, "c": created})
    migrate_db(engine)
    migrate_db(engine)  # 幂等
    Session = sessionmaker(bind=engine, autoflush=False)
    session = Session()
    try:
        rows = dict(session.execute(text(
            "SELECT order_no, trade_no FROM payment_orders")).fetchall())
        assert rows["PG-OLD-1"] == "T-PG-DUP"
        assert rows["PG-OLD-2"] == "T-PG-DUP#dup-PG-OLD-2"
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO payment_orders (order_no,user_id,sku_id,title,amount_fen,"
                    "provider,status,trade_no,created_at) VALUES "
                    "('PG-OLD-3','u-pg','pro_monthly','t',1990,'epay','paid','T-PG-DUP',now())"))

        # 迟到付款入队 + 人工履约（真 PG 事务/时区）
        past = datetime.now(timezone.utc) - timedelta(minutes=5)
        session.add(PaymentOrder(
            order_no="PG-LATE", user_id="u-pg-late", sku_id="pro_monthly",
            title="t", amount_fen=1990, provider="epay", status="pending",
            expire_at=past, pricing_version="v1", grant_tokens=1_200_000,
            snapshot_tier="pro", snapshot_tier_days=30,
            late_payment_status="none", callback_count=0))
        session.commit()
        ok, outcome = main.handle_payment_callback(
            session, "epay", "PG-LATE", trade_no="T-PG-LATE",
            amount_value="19.90", merchant_id="1001", expected_merchant_id="1001")
        assert ok and outcome == "late_queued"
        session.expire_all()
        order = session.query(PaymentOrder).filter_by(order_no="PG-LATE").first()
        assert order.status == "closed" and order.late_payment_status == "queued"
        assert order.callback_count == 1 and order.paid_amount_fen == 1990

        from tests.helpers import make_request
        out = main.admin_resolve_late_payment(
            "PG-LATE", main.LatePaymentResolveRequest(action="fulfill"),
            make_request(method="POST", path="/api/admin/late_payments"),
            db=session)
        assert out["status"] == "fulfilled"
        session.expire_all()
        user = session.query(UserQuota).filter_by(user_id="u-pg-late").first()
        assert user.token_balance == 1_250_000 and user.tier == "pro"

        # 退款冲销（快照单）
        refund = main.admin_refund_order(
            "PG-LATE", main.RefundRequest(reason="pg refund"),
            make_request(method="POST", path="/api/admin/orders"),
            db=session)
        assert refund["ok"] is True and refund["tier"] == "free"
    finally:
        session.close()
        engine.dispose()
