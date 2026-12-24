"""H1 支付硬化：resume 通道绑定、迟到付款队列、trade_no 唯一、建单幂等键、
legacy 退款正式处置、回调计数/金额快照校验。全部 mock/沙箱签名，无真实支付。"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from app import config as cfg
from app import main
from app.database import AuditLog, LatePaymentCase, PaymentOrder, UserQuota, migrate_db
from tests.helpers import jwt_headers, make_request, signed_epay_params, signed_xunhu_params


def _order(session, no, provider="epay", amount=1990, uid="u-h1", sku="pro_monthly",
           status="pending", expire_at=None, **kw):
    order = PaymentOrder(
        order_no=no, user_id=uid, sku_id=sku, title="测试商品",
        amount_fen=amount, provider=provider, status=status,
        expire_at=expire_at, pricing_version="v1",
        grant_tokens=1_200_000, snapshot_tier="pro", snapshot_tier_days=30,
        late_payment_status="none", callback_count=0, **kw,
    )
    session.add(order)
    session.commit()
    return order


def _get(session, no):
    session.expire_all()
    return session.query(PaymentOrder).filter_by(order_no=no).first()


def _balance(session, uid):
    session.expire_all()
    row = session.query(UserQuota).filter_by(user_id=uid).first()
    return row.token_balance if row else None


def _epay(session, params):
    req = make_request(path="/api/pay/notify/epay", method="POST", form=params)
    return asyncio.run(main.epay_notify(req, db=session))


def _admin_req():
    return make_request(method="POST", path="/api/admin/late_payments",
                        headers={"x-forwarded-for": "203.0.113.9"})


# ---------- 1. resume 通道绑定 ----------

def test_resume_rejects_provider_switch_and_audits(db_env, monkeypatch):
    session = db_env.session
    future = datetime.now(timezone.utc) + timedelta(minutes=20)
    _order(session, "R-EPAY", provider="epay", expire_at=future, uid="u-resume")
    # 当前配置 mock != 建单 epay：拒绝并审计，不生成新通道链接
    with pytest.raises(HTTPException) as exc:
        asyncio.run(main.resume_order(
            main.ResumeOrderRequest(order_no="R-EPAY"),
            make_request(path="/api/pay/resume", method="POST",
                         headers=jwt_headers("u-resume")),
            db=session))
    assert exc.value.status_code == 409
    log = session.query(AuditLog).filter_by(
        action="pay.resume_provider_mismatch", target="R-EPAY").first()
    assert log and "order_provider=epay" in log.detail

    # 通道一致时正常续付（mock 单）
    _order(session, "R-MOCK", provider="mock", expire_at=future, uid="u-resume")
    ok = asyncio.run(main.resume_order(
        main.ResumeOrderRequest(order_no="R-MOCK"),
        make_request(path="/api/pay/resume", method="POST",
                     headers=jwt_headers("u-resume")),
        db=session))
    assert ok["provider"] == "mock" and "mock_checkout" in ok["pay_url"]


# ---------- 2/6/7. 回调计数、金额快照、trade_no 冲突、重放 ----------

def test_callback_count_paid_amount_and_replay(db_env):
    session = db_env.session
    _order(session, "CB-1", amount=1990, uid="u-cb")
    resp = _epay(session, signed_epay_params("CB-1", money="19.90", trade_no="T-CB-1"))
    assert resp.status_code == 200 and resp.body == b"success"
    order = _get(session, "CB-1")
    assert order.status == "paid" and order.paid_amount_fen == 1990
    assert order.callback_count == 1 and order.last_callback_at is not None
    assert _balance(session, "u-cb") == 1_250_000

    # 重放：幂等 success、计数递增、不重复发放
    again = _epay(session, signed_epay_params("CB-1", money="19.90", trade_no="T-CB-1"))
    assert again.status_code == 200
    assert _get(session, "CB-1").callback_count == 2
    assert _balance(session, "u-cb") == 1_250_000

    # 金额不一致（已 paid 也拒）：计数递增、审计、余额不变
    bad = _epay(session, signed_epay_params("CB-1", money="0.01", trade_no="T-CB-1"))
    assert bad.status_code == 400
    assert _get(session, "CB-1").callback_count == 3
    assert _balance(session, "u-cb") == 1_250_000
    assert session.query(AuditLog).filter_by(
        action="pay.callback_rejected", target="CB-1").count() == 1


def test_callback_trade_no_conflict_and_channel_switch(db_env):
    session = db_env.session
    _order(session, "CB-2", amount=1990, uid="u-cb2")
    assert _epay(session, signed_epay_params("CB-2", money="19.90",
                                             trade_no="T-SHARED")).status_code == 200
    # 另一订单回调撞已绑定 trade_no：拒绝审计、不履约
    _order(session, "CB-3", amount=1990, uid="u-cb3")
    resp = _epay(session, signed_epay_params("CB-3", money="19.90", trade_no="T-SHARED"))
    assert resp.status_code == 400
    assert _get(session, "CB-3").status == "pending"
    assert _balance(session, "u-cb3") is None
    log = session.query(AuditLog).filter_by(
        action="pay.callback_rejected", target="CB-3").first()
    assert "trade_no_conflict" in log.detail

    # 通道切换：xunhu 回调打 epay 订单拒绝
    req = make_request(path="/api/pay/notify/xunhu", method="POST",
                       form=signed_xunhu_params("CB-3", total_fee="19.90"))
    resp2 = asyncio.run(main.xunhu_notify(req, db=session))
    assert resp2.status_code == 400 and _get(session, "CB-3").status == "pending"


def test_trade_no_unique_index_and_migration_dedupe(tmp_path):
    # 老库：无唯一索引、含重复与空 trade_no，迁移去重后建索引且可重复执行
    engine = create_engine(f"sqlite:///{tmp_path/'old.db'}", future=True)
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE payment_orders (order_no VARCHAR(64) PRIMARY KEY, "
            "user_id VARCHAR(128), sku_id VARCHAR(64), title VARCHAR(128), "
            "amount_fen INTEGER, provider VARCHAR(32), status VARCHAR(24), "
            "trade_no VARCHAR(128), created_at DATETIME, paid_at DATETIME)"))
        conn.execute(text(
            "CREATE TABLE token_ledgers (id INTEGER PRIMARY KEY, user_id VARCHAR(128), "
            "model VARCHAR(128), prompt_tokens INTEGER, completion_tokens INTEGER, "
            "total_tokens INTEGER, weighted_tokens INTEGER, request_id VARCHAR(128), "
            "created_at DATETIME)"))
        for no, trade, created in [
            ("OLD-1", "T-DUP", "2026-01-01 00:00:00"),
            ("OLD-2", "T-DUP", "2026-01-02 00:00:00"),
            ("OLD-3", "", "2026-01-03 00:00:00"),
            ("OLD-4", None, "2026-01-04 00:00:00"),
        ]:
            conn.execute(text(
                "INSERT INTO payment_orders VALUES (:no,'u','pro_monthly','t',1990,"
                "'epay','paid',:trade,:created,NULL)"),
                {"no": no, "trade": trade, "created": created})
    migrate_db(engine)
    migrate_db(engine)  # 幂等
    with engine.connect() as conn:
        rows = dict(conn.execute(text(
            "SELECT order_no, trade_no FROM payment_orders")).fetchall())
    assert rows["OLD-1"] == "T-DUP"                # 最早保留原值
    assert rows["OLD-2"] == "T-DUP#dup-OLD-2"      # 其余加后缀不丢数据
    assert rows["OLD-3"] is None and rows["OLD-4"] is None
    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO payment_orders (order_no,user_id,sku_id,title,amount_fen,"
                "provider,status,trade_no,created_at) VALUES "
                "('OLD-5','u','pro_monthly','t',1990,'epay','paid','T-DUP',"
                "'2026-01-05 00:00:00')"))
    engine.dispose()


# ---------- 2. 迟到付款队列全流程 ----------

def test_late_payment_queue_fulfill_and_refund_mark(db_env):
    session = db_env.session
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    _order(session, "LATE-1", amount=1990, uid="u-late", expire_at=past)
    resp = _epay(session, signed_epay_params("LATE-1", money="19.90", trade_no="T-LATE-1"))
    # 入队后回 success 停止重试；不自动履约
    assert resp.status_code == 200 and resp.body == b"success"
    order = _get(session, "LATE-1")
    assert order.status == "closed" and order.late_payment_status == "queued"
    assert order.paid_amount_fen == 1990 and order.trade_no == "T-LATE-1"
    assert order.callback_count == 1
    assert _balance(session, "u-late") is None

    # 重复迟到回调幂等：仍 success、队列只一项、计数递增
    again = _epay(session, signed_epay_params("LATE-1", money="19.90", trade_no="T-LATE-1"))
    assert again.status_code == 200
    assert session.query(LatePaymentCase).filter_by(order_no="LATE-1").count() == 1
    case = session.query(LatePaymentCase).filter_by(order_no="LATE-1").first()
    assert case.callback_count == 2
    assert _get(session, "LATE-1").callback_count == 2

    # 管理员队列列表：age/overdue 字段
    listing = main.admin_list_late_payments(db=session)
    assert listing["total"] == 1 and listing["sla_hours"] == 24
    item = listing["items"][0]
    assert item["order_no"] == "LATE-1" and item["overdue"] is False
    assert item["age_seconds"] >= 0 and item["order"]["status"] == "closed"
    # 超 24h 标记 overdue
    case.created_at = datetime.now(timezone.utc) - timedelta(hours=25)
    session.commit()
    assert main.admin_list_late_payments(db=session)["items"][0]["overdue"] is True

    # 人工履约（按快照）
    out = main.admin_resolve_late_payment(
        "LATE-1", main.LatePaymentResolveRequest(action="fulfill", note="核对到账"),
        _admin_req(), db=session)
    assert out["ok"] is True and out["status"] == "fulfilled"
    order = _get(session, "LATE-1")
    assert order.status == "paid" and order.late_payment_status == "accepted"
    assert _balance(session, "u-late") == 1_250_000
    # 同动作重复处置幂等；改处置方式冲突
    replay = main.admin_resolve_late_payment(
        "LATE-1", main.LatePaymentResolveRequest(action="fulfill"),
        _admin_req(), db=session)
    assert replay["idempotent_replay"] is True
    assert _balance(session, "u-late") == 1_250_000
    with pytest.raises(HTTPException) as exc:
        main.admin_resolve_late_payment(
            "LATE-1", main.LatePaymentResolveRequest(action="refund_mark"),
            _admin_req(), db=session)
    assert exc.value.status_code == 409

    # 第二单走渠道退款标记
    _order(session, "LATE-2", amount=1990, uid="u-late2", expire_at=past)
    assert _epay(session, signed_epay_params(
        "LATE-2", money="19.90", trade_no="T-LATE-2")).status_code == 200
    out2 = main.admin_resolve_late_payment(
        "LATE-2",
        main.LatePaymentResolveRequest(action="refund_mark", note="渠道已退",
                                       refund_trade_no="R-9"),
        _admin_req(), db=session)
    assert out2["status"] == "refund_marked"
    order2 = _get(session, "LATE-2")
    assert order2.status == "closed" and order2.late_payment_status == "rejected"
    assert order2.refund_amount_fen == 1990 and order2.refund_trade_no == "R-9"
    assert _balance(session, "u-late2") is None  # 从未履约
    assert main.admin_list_late_payments(db=session)["total"] == 0


# ---------- 4. 建单幂等键 ----------

def _create(session, uid, sku="pro_monthly", key=None):
    headers = jwt_headers(uid)
    if key:
        headers["idempotency-key"] = key
    return asyncio.run(main.create_order(
        main.CreateOrderRequest(sku_id=sku),
        make_request(path="/api/pay/create", method="POST", headers=headers),
        db=session))


def test_create_order_idempotency_key(db_env):
    session = db_env.session
    first = _create(session, "u-idem", key="key-1")
    second = _create(session, "u-idem", key="key-1")
    assert second["order_no"] == first["order_no"]
    assert second["idempotent_replay"] is True
    assert session.query(PaymentOrder).filter_by(user_id="u-idem").count() == 1

    # 同 key 不同 sku 冲突拒绝
    with pytest.raises(HTTPException) as exc:
        _create(session, "u-idem", sku="pack_500k", key="key-1")
    assert exc.value.status_code == 409
    assert session.query(PaymentOrder).filter_by(user_id="u-idem").count() == 1

    # 不同用户同 key 互不影响；无 key 每次新建
    other = _create(session, "u-idem-2", key="key-1")
    assert other["order_no"] != first["order_no"]
    a = _create(session, "u-idem")
    b = _create(session, "u-idem")
    assert a["order_no"] != b["order_no"]

    # 订单过期关闭后 key 释放，可复用新建
    order = _get(session, first["order_no"])
    order.expire_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    session.commit()
    third = _create(session, "u-idem", key="key-1")
    assert third["order_no"] != first["order_no"]
    assert _get(session, first["order_no"]).status == "closed"


# ---------- 5. legacy 退款正式处置 ----------

def test_legacy_refund_requires_confirm_and_manual_disposition(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u-legacy-h1")
    user = session.query(UserQuota).filter_by(user_id="u-legacy-h1").first()
    user.tier = "pro"
    user.tier_expires_at = datetime.now(timezone.utc) + timedelta(days=10)
    user.token_balance = 800_000
    session.add(PaymentOrder(
        order_no="OLD-H1", user_id="u-legacy-h1", sku_id="pro_monthly",
        title="历史订单", amount_fen=1990, provider="mock", status="paid",
        pricing_version="legacy", grant_tokens=None,
        snapshot_tier=None, snapshot_tier_days=None))
    session.commit()

    # 未确认：409 且状态不变
    with pytest.raises(HTTPException) as exc:
        main.admin_refund_order("OLD-H1", main.RefundRequest(reason="退款"),
                                _admin_req(), db=session)
    assert exc.value.status_code == 409
    assert _get(session, "OLD-H1").status == "paid"
    assert _balance(session, "u-legacy-h1") == 800_000

    # 确认 + 手工回收量 + 手工等级处置
    out = main.admin_refund_order(
        "OLD-H1",
        main.RefundRequest(reason="人工核对后退款", confirm_legacy=True,
                           manual_clawback_tokens=500_000,
                           manual_tier="free"),
        _admin_req(), db=session)
    assert out["ok"] is True and out["legacy"] is True
    assert out["clawback_tokens"] == 500_000
    assert out["actual_clawback_tokens"] == 500_000
    assert out["token_balance"] == 300_000
    assert out["tier"] == "free"
    log = session.query(AuditLog).filter_by(
        action="admin.refund_order", target="OLD-H1").first()
    assert "legacy=1" in log.detail and "confirm_legacy=1" in log.detail
    assert "manual_clawback=500000" in log.detail and "manual_tier=free" in log.detail
