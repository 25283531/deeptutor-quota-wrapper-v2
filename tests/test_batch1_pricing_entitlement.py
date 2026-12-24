"""批1：价格版本+订单/账本快照+entitlement 账本（延后权益/退款冲销/迁移）。"""

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, inspect as sa_inspect, text
from sqlalchemy.orm import sessionmaker

from app import config as cfg
from app import main
from app.database import (
    EntitlementEvent,
    PaymentOrder,
    PricingVersion,
    TokenLedger,
    UserQuota,
    migrate_db,
)
from app.entitlements import recompute_entitlements
from app.membership import ensure_utc
from app.pricing import ensure_pricing_version
from tests.helpers import internal_headers, jwt_headers, make_request


def _user(session, uid):
    session.expire_all()
    return session.query(UserQuota).filter_by(user_id=uid).first()


def _create_order(session, uid, sku_id="pro_monthly"):
    out = asyncio.run(
        main.create_order(
            main.CreateOrderRequest(sku_id=sku_id),
            make_request(path="/api/pay/create", method="POST", headers=jwt_headers(uid)),
            db=session,
        )
    )
    return session.query(PaymentOrder).filter_by(order_no=out["order_no"]).first()


def _admin_req():
    return make_request(method="POST", path="/api/admin/orders/x/refund",
                        headers={"x-forwarded-for": "203.0.113.9"})


def test_create_order_snapshots_pricing_and_fulfill_ignores_later_config_change(db_env, monkeypatch):
    session = db_env.session
    order = _create_order(session, "u-snap")
    assert order.pricing_version == "v1"
    assert order.amount_fen == 1990 and order.grant_tokens == 1_200_000
    assert order.snapshot_tier == "pro" and order.snapshot_tier_days == 30
    assert order.provider == "mock"
    assert session.query(PricingVersion).filter_by(version="v1").count() == 1

    # 建单后 config 调价/改发放：履约仍按快照
    changed = cfg.ProductSKU(
        sku_id="pro_monthly", title="改价", description="x", price_fen=2990,
        grant_tokens=10, upgrade_tier="pro", tier_days=1,
    )
    monkeypatch.setitem(cfg.PRODUCT_SKUS, "pro_monthly", changed)
    assert main.fulfill_order_idempotent(session, order.order_no, "T-SNAP") is True
    user = _user(session, "u-snap")
    assert user.token_balance == 50_000 + 1_200_000
    assert user.tier == "pro"
    assert ensure_utc(user.tier_expires_at) > datetime.now(timezone.utc) + timedelta(days=29)

    # 新建单在调价后生成 v2，旧版本保留
    order2 = _create_order(session, "u-snap2")
    assert order2.pricing_version == "v2" and order2.grant_tokens == 10
    assert session.query(PricingVersion).count() == 2


def test_deduct_ledger_records_pricing_version_and_multiplier(db_env, monkeypatch):
    session = db_env.session
    main.get_or_create_user(session, "u-ledger")
    req = make_request(path="/internal/deduct", method="POST", headers=internal_headers("u-ledger"))
    main.internal_deduct(
        main.DeductRequest(user_id="u-ledger", model="tutor-pro", total_tokens=100, request_id="r-v1"),
        req, db=session,
    )
    row = session.query(TokenLedger).filter_by(request_id="r-v1").first()
    assert row.pricing_version == "v1" and row.multiplier == 2.0 and row.entry_type == "usage"

    monkeypatch.setitem(cfg.MODEL_MULTIPLIERS, "tutor-pro", 3.0)
    monkeypatch.setitem(cfg.DELIVERABLE_MODELS, "tutor-pro", 3.0)
    main.internal_deduct(
        main.DeductRequest(user_id="u-ledger", model="tutor-pro", total_tokens=100, request_id="r-v2"),
        req, db=session,
    )
    row2 = session.query(TokenLedger).filter_by(request_id="r-v2").first()
    assert row2.pricing_version == "v2" and row2.multiplier == 3.0 and row2.weighted_tokens == 300
    # 历史行快照不被改写
    session.expire_all()
    assert session.query(TokenLedger).filter_by(request_id="r-v1").first().multiplier == 2.0


def test_max_buying_pro_queues_and_activates_after_max_expires(db_env):
    session = db_env.session
    now = datetime.now(timezone.utc)
    main.admin_set_tier(main.SetTierRequest(user_id="u-queue", tier="max", days=10),
                        make_request(method="POST"), db=session)
    order = _create_order(session, "u-queue", "pro_monthly")
    assert main.fulfill_order_idempotent(session, order.order_no, "T-Q") is True

    user = _user(session, "u-queue")
    assert user.tier == "max"  # 期间等级仍 max
    event = session.query(EntitlementEvent).filter_by(order_no=order.order_no).first()
    assert event.event_type == "deferred" and event.status == "queued"
    assert ensure_utc(event.starts_at) >= now + timedelta(days=9)
    assert ensure_utc(event.expires_at) >= now + timedelta(days=39)

    # max 到期后重算：排队 pro 接续生效
    tier, exp = recompute_entitlements(session, user, now + timedelta(days=11))
    session.commit()
    assert tier == "pro"
    assert ensure_utc(exp) >= now + timedelta(days=39)
    session.expire_all()
    event = session.query(EntitlementEvent).filter_by(order_no=order.order_no).first()
    assert event.status == "active"
    assert session.query(EntitlementEvent).filter_by(event_type="consume").count() == 1


def test_refund_max_falls_back_to_queued_pro(db_env):
    session = db_env.session
    max_order = _create_order(session, "u-rb", "max_monthly")
    assert main.fulfill_order_idempotent(session, max_order.order_no, "T-MAX") is True
    pro_order = _create_order(session, "u-rb", "pro_monthly")
    assert main.fulfill_order_idempotent(session, pro_order.order_no, "T-PRO") is True
    assert _user(session, "u-rb").tier == "max"

    out = main.admin_refund_order(max_order.order_no, main.RefundRequest(reason="退max"),
                                  _admin_req(), db=session)
    assert out["tier"] == "pro" and out["clawback_tokens"] == 8_000_000
    user = _user(session, "u-rb")
    assert user.tier == "pro"
    assert user.token_balance == 50_000 + 1_200_000
    max_event = session.query(EntitlementEvent).filter_by(
        order_no=max_order.order_no, event_type="grant").first()
    assert max_event.status == "reversed" and max_event.reversed_at is not None
    reversal = session.query(TokenLedger).filter_by(entry_type="refund_reversal").first()
    assert reversal.weighted_tokens == -8_000_000
    assert reversal.pricing_version == max_order.pricing_version
    assert session.query(EntitlementEvent).filter_by(event_type="refund_reversal").count() == 1


def test_refund_only_order_falls_back_to_free_and_renewal_extends(db_env):
    session = db_env.session
    o1 = _create_order(session, "u-renew", "pro_monthly")
    assert main.fulfill_order_idempotent(session, o1.order_no, "T1") is True
    exp1 = ensure_utc(_user(session, "u-renew").tier_expires_at)
    o2 = _create_order(session, "u-renew", "pro_monthly")
    assert main.fulfill_order_idempotent(session, o2.order_no, "T2") is True
    exp2 = ensure_utc(_user(session, "u-renew").tier_expires_at)
    assert abs((exp2 - exp1).total_seconds() / 86400 - 30) < 0.01  # 同档续费顺延不回归

    # 退续费单：回到第一单的到期；再退第一单：free
    out = main.admin_refund_order(o2.order_no, main.RefundRequest(), _admin_req(), db=session)
    assert out["tier"] == "pro"
    assert abs((ensure_utc(_user(session, "u-renew").tier_expires_at) - exp1).total_seconds()) < 2
    out = main.admin_refund_order(o1.order_no, main.RefundRequest(), _admin_req(), db=session)
    assert out["tier"] == "free" and _user(session, "u-renew").tier_expires_at is None


def test_upgrade_then_refund_upgrade_restores_pro(db_env):
    session = db_env.session
    pro = _create_order(session, "u-up-rb", "pro_monthly")
    assert main.fulfill_order_idempotent(session, pro.order_no, "T-P") is True
    pro_exp = ensure_utc(_user(session, "u-up-rb").tier_expires_at)
    maxi = _create_order(session, "u-up-rb", "max_monthly")
    assert main.fulfill_order_idempotent(session, maxi.order_no, "T-M") is True
    user = _user(session, "u-up-rb")
    assert user.tier == "max"
    assert abs((ensure_utc(user.tier_expires_at) - pro_exp).total_seconds() / 86400 - 30) < 0.01
    out = main.admin_refund_order(maxi.order_no, main.RefundRequest(), _admin_req(), db=session)
    assert out["tier"] == "pro"
    assert abs((ensure_utc(_user(session, "u-up-rb").tier_expires_at) - pro_exp).total_seconds()) < 2


def test_migration_old_db_idempotent_and_legacy_not_fabricated(tmp_path):
    db_file = tmp_path / "old.db"
    engine = create_engine(f"sqlite:///{db_file}", future=True)
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE payment_orders (order_no VARCHAR(64) PRIMARY KEY, user_id VARCHAR(128),"
            " sku_id VARCHAR(64), title VARCHAR(128), amount_fen INTEGER, provider VARCHAR(32),"
            " status VARCHAR(24), trade_no VARCHAR(128), created_at DATETIME, paid_at DATETIME)"
        ))
        conn.execute(text(
            "CREATE TABLE token_ledgers (id INTEGER PRIMARY KEY, user_id VARCHAR(128),"
            " model VARCHAR(128), prompt_tokens INTEGER, completion_tokens INTEGER,"
            " total_tokens INTEGER, weighted_tokens INTEGER, request_id VARCHAR(128),"
            " created_at DATETIME)"
        ))
        conn.execute(text(
            "INSERT INTO payment_orders VALUES ('OLD-1','u-old','pro_monthly','t',1990,'mock',"
            "'paid','T-OLD','2026-01-01 00:00:00','2026-01-01 00:01:00')"
        ))
        conn.execute(text(
            "INSERT INTO token_ledgers VALUES (1,'u-old','tutor-pro',0,0,100,200,'r-old',"
            "'2026-01-01 00:02:00')"
        ))
    migrate_db(engine)
    migrate_db(engine)  # 重复执行不报错

    insp = sa_inspect(engine)
    assert "pricing_versions" in insp.get_table_names()
    assert "entitlement_events" in insp.get_table_names()
    order_cols = {c["name"] for c in insp.get_columns("payment_orders")}
    assert {"pricing_version", "grant_tokens", "snapshot_tier", "snapshot_tier_days",
            "paid_amount_fen", "callback_count", "last_callback_at",
            "late_payment_status", "refund_amount_fen", "refund_trade_no"} <= order_cols

    Session = sessionmaker(bind=engine, future=True)
    with Session() as session:
        order = session.query(PaymentOrder).filter_by(order_no="OLD-1").first()
        assert order.pricing_version == "legacy"
        assert order.grant_tokens is None and order.snapshot_tier is None
        assert order.snapshot_tier_days is None  # 无法确证，不伪造
        assert order.late_payment_status == "none" and order.callback_count == 0
        ledger = session.query(TokenLedger).filter_by(request_id="r-old").first()
        assert ledger.pricing_version == "legacy" and ledger.multiplier is None
        assert ledger.entry_type == "usage"
        # 播种 v1 不回填历史行
        version = ensure_pricing_version(session)
        session.commit()
        assert version.version == "v1"
        session.expire_all()
        assert session.query(PaymentOrder).filter_by(order_no="OLD-1").first().pricing_version == "legacy"
    engine.dispose()
