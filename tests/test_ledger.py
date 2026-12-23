"""P0-3a/3b 账务一致性：数据库唯一真相源、原子扣减、幂等去重、并发履约。"""

import concurrent.futures

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app import main
from app.database import PaymentOrder, TokenLedger, UserQuota
from tests.helpers import internal_headers, make_request


def _internal_req(uid="u1", path="/internal/deduct"):
    return make_request(path=path, method="POST", headers=internal_headers(uid))


def _balance(session, uid):
    session.expire_all()
    row = session.query(UserQuota).filter(UserQuota.user_id == uid).first()
    return row.token_balance if row else None


def test_unique_index_created(db_env):
    with db_env.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name='uq_token_ledger_user_request'"
            )
        ).fetchall()
    assert len(rows) == 1


def test_deduct_is_atomic_and_clamped_at_zero(db_env, lease_engine):
    session = db_env.session
    main.get_or_create_user(session, "u1")

    out = main.internal_deduct(
        main.DeductRequest(
            user_id="u1",
            model="tutor-pro",
            prompt_tokens=30000,
            completion_tokens=30000,
            total_tokens=60000,
            request_id="r1",
        ),
        _internal_req("u1"),
        db=session,
    )
    # tutor-pro 倍率 2.0 → 120000，初始 50000 → 钳制为 0
    assert out["weighted_deducted"] == 120000
    assert out["remaining_balance"] == 0
    row = session.query(UserQuota).filter_by(user_id="u1").first()
    assert row.token_balance == 0 and row.total_used_tokens == 120000
    assert lease_engine.redis.set_calls == []

    checked = main.internal_check(main.CheckRequest(user_id="u1"), _internal_req("u1", "/internal/check"), db=session)
    assert checked["allowed"] is False
    assert checked["reason"].startswith("您的 Token 额度已用尽")


def test_negative_legacy_balance_clamped_after_deduct(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u-neg")
    session.query(UserQuota).filter_by(user_id="u-neg").update({"token_balance": -50})
    session.commit()
    main.internal_deduct(
        main.DeductRequest(user_id="u-neg", model="tutor-fast", total_tokens=10, request_id="r-neg"),
        _internal_req("u-neg"),
        db=session,
    )
    assert _balance(session, "u-neg") == 0


def test_sequential_deduct_idempotency_by_request_id(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u2")

    first = main.internal_deduct(
        main.DeductRequest(user_id="u2", model="tutor-fast", total_tokens=1000, request_id="req-1"),
        _internal_req("u2"),
        db=session,
    )
    second = main.internal_deduct(
        main.DeductRequest(user_id="u2", model="tutor-fast", total_tokens=1000, request_id="req-1"),
        _internal_req("u2"),
        db=session,
    )
    assert first["remaining_balance"] == 49000
    assert second["remaining_balance"] == 49000
    assert second.get("idempotent") is True
    assert second["weighted_deducted"] == 1000
    assert _balance(session, "u2") == 49000
    assert session.query(TokenLedger).filter_by(user_id="u2", request_id="req-1").count() == 1

    third = main.internal_deduct(
        main.DeductRequest(user_id="u2", model="tutor-fast", total_tokens=500, request_id="req-2"),
        _internal_req("u2"),
        db=session,
    )
    assert third["remaining_balance"] == 48500 and third.get("idempotent") is None


def test_direct_duplicate_ledger_row_rejected_by_db(db_env):
    session = db_env.session
    session.add(TokenLedger(user_id="ux", model="tutor-fast", total_tokens=1, weighted_tokens=1, request_id="dup"))
    session.commit()
    session.add(TokenLedger(user_id="ux", model="tutor-fast", total_tokens=1, weighted_tokens=1, request_id="dup"))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_concurrent_duplicate_deduct_bills_once(db_env):
    main.get_or_create_user(db_env.session, "u-conc")

    def worker(_):
        session = db_env.Session()
        try:
            return main.internal_deduct(
                main.DeductRequest(
                    user_id="u-conc",
                    model="tutor-fast",
                    total_tokens=2000,
                    request_id="req-concurrent",
                ),
                _internal_req("u-conc"),
                db=session,
            )
        finally:
            session.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    assert all(r["ok"] for r in results)
    assert _balance(db_env.session, "u-conc") == 48000
    assert db_env.session.query(TokenLedger).filter_by(
        user_id="u-conc", request_id="req-concurrent"
    ).count() == 1


def test_admin_topup_uses_atomic_increment(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u-top")
    out = main.admin_topup(
        main.TopupRequest(user_id="u-top", tokens=1000), make_request(method="POST"), db=session
    )
    assert out["token_balance"] == 51000
    assert _balance(session, "u-top") == 51000


def test_fulfill_order_grants_once_concurrently(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u3")
    order = PaymentOrder(
        order_no="DT-CONC",
        user_id="u3",
        sku_id="pack_500k",
        title="pack",
        amount_fen=990,
        provider="mock",
        status="pending",
    )
    session.add(order)
    session.commit()

    def worker(_):
        worker_session = db_env.Session()
        try:
            return main.fulfill_order_idempotent(worker_session, "DT-CONC", "T-CONC")
        finally:
            worker_session.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    assert all(r is True for r in results)
    assert _balance(session, "u3") == 550000
    fresh = session.query(PaymentOrder).filter_by(order_no="DT-CONC").first()
    assert fresh.status == "paid" and fresh.trade_no == "T-CONC"

    # 已支付订单再次履约不重复发卡
    assert main.fulfill_order_idempotent(session, "DT-CONC") is True
    assert _balance(session, "u3") == 550000


def test_fulfill_order_adds_grant_atomically(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u4")
    order = PaymentOrder(
        order_no="DT-A1",
        user_id="u4",
        sku_id="pack_500k",
        title="pack",
        amount_fen=990,
        provider="mock",
        status="pending",
    )
    session.add(order)
    session.commit()
    assert main.fulfill_order_idempotent(session, "DT-A1", "T1") is True
    assert _balance(session, "u4") == 550000
    assert main.fulfill_order_idempotent(session, "DT-MISSING") is False
