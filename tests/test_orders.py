"""P1-8 订单闭环：超时关闭、续付、退款回收、对账导出、审计日志与轻量摘要接口。"""

import asyncio
import csv
import io
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app import main
from app.database import AuditLog, PaymentOrder, UserQuota
from tests.helpers import jwt_headers, make_request

NOW = datetime.now(timezone.utc)


def _order(
    session,
    order_no,
    uid="u1",
    sku_id="pro_monthly",
    amount_fen=None,
    provider="mock",
    status="pending",
    expire_at=None,
    user_id_value=None,
):
    if amount_fen is None:
        amount_fen = {"pro_monthly": 1990, "max_monthly": 9900, "pack_500k": 990}[sku_id]
    order = PaymentOrder(
        order_no=order_no,
        user_id=user_id_value if user_id_value is not None else uid,
        sku_id=sku_id,
        title="测试商品",
        amount_fen=amount_fen,
        provider=provider,
        status=status,
        expire_at=expire_at,
    )
    session.add(order)
    session.commit()
    return order


def _balance(session, uid):
    session.expire_all()
    row = session.query(UserQuota).filter(UserQuota.user_id == uid).first()
    return row.token_balance if row else None


def _admin_req(ip="203.0.113.9", path="/api/admin/orders"):
    return make_request(method="POST", path=path, headers={"x-forwarded-for": ip})


def test_create_order_sets_expire_at_and_returns_it(db_env):
    session = db_env.session
    out = asyncio.run(
        main.create_order(
            main.CreateOrderRequest(sku_id="pro_monthly"),
            make_request(path="/api/pay/create", method="POST", headers=jwt_headers("u-create")),
            db=session,
        )
    )
    assert out["order_no"].startswith("DT")
    assert out["expire_at"].endswith("+00:00")
    assert out["pay_url"].startswith("/api/pay/mock_checkout?order_no=")
    order = session.query(PaymentOrder).filter_by(order_no=out["order_no"]).first()
    assert order.status == "pending" and order.expire_at is not None
    delta = order.expire_at - datetime.now(timezone.utc).replace(tzinfo=None)
    assert timedelta(minutes=115) < delta < timedelta(minutes=125)  # TTL 默认 120 分钟


def test_expired_order_is_closed_and_cannot_be_paid(db_env, monkeypatch):
    session = db_env.session
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    _order(session, "O-EXP", "u-exp", expire_at=past, status="pending")

    # 回调要素校验会先将过期待支付单关闭并拒绝
    assert main.validate_callback_order(session, "O-EXP", "mock") is False
    order = session.query(PaymentOrder).filter_by(order_no="O-EXP").first()
    assert order.status == "closed" and order.closed_at is not None
    assert main.fulfill_order_idempotent(session, "O-EXP") is False

    # 收银台、续付、mock 回调均拒绝已关闭订单
    with pytest.raises(HTTPException) as exc:
        main.mock_checkout_page("O-EXP", db=session)
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            main.resume_order(
                main.ResumeOrderRequest(order_no="O-EXP"),
                make_request(path="/api/pay/resume", method="POST", headers=jwt_headers("u-exp")),
                db=session,
            )
        )
    assert exc.value.status_code == 400

    # H1：过期订单收到成功回调不自动履约，进迟到付款异常队列人工处置
    # （mock 回调须带一次性 HMAC token，审计 H-3）
    from app import payment as _payment

    resp = asyncio.run(
        main.mock_notify(
            make_request(path="/api/pay/notify/mock", method="POST",
                         form={"order_no": "O-EXP",
                               "token": _payment.make_mock_token("O-EXP", 1990)}),
            db=session,
        )
    )
    assert resp.status_code == 303
    session.expire_all()
    order = session.query(PaymentOrder).filter_by(order_no="O-EXP").first()
    assert order.status == "closed" and order.late_payment_status == "queued"
    assert _balance(session, "u-exp") is None  # 未自动履约


def test_get_my_quota_closes_expired_orders_and_labels_status(db_env):
    session = db_env.session
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    _order(session, "O-LAZY", "u-lazy", expire_at=past, status="pending")
    data = main.get_my_quota(
        make_request(headers=jwt_headers("u-lazy"), path="/api/vip/me"), db=session
    )
    assert data["authenticated"] is True
    row = data["recent_orders"][0]
    assert row["status"] == "closed" and row["status_label"] == "已关闭"
    assert "expire_at" in row
    assert main._order_is_expired(session.query(PaymentOrder).filter_by(order_no="O-LAZY").first()) is False


def test_close_expired_orders_scoped_by_user(db_env):
    session = db_env.session
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    _order(session, "O-A", "u-a", expire_at=past)
    _order(session, "O-B", "u-b", expire_at=past)
    assert main.close_expired_orders(session, user_id="u-a") == 1
    assert session.query(PaymentOrder).filter_by(order_no="O-A").first().status == "closed"
    assert session.query(PaymentOrder).filter_by(order_no="O-B").first().status == "pending"
    assert main.close_expired_orders(session) == 1
    assert session.query(PaymentOrder).filter_by(order_no="O-B").first().status == "closed"


def test_resume_order_owner_pending_only(db_env):
    session = db_env.session
    future = datetime.now(timezone.utc) + timedelta(minutes=20)
    _order(session, "O-RESUME", "u-owner", expire_at=future)
    _order(session, "O-PAID", "u-owner", status="paid", expire_at=future)

    req = lambda uid, no: main.ResumeOrderRequest(order_no=no)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            main.resume_order(
                req("u-owner", "O-RESUME"),
                make_request(path="/api/pay/resume", method="POST"),
                db=session,
            )
        )
    assert exc.value.status_code == 401

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            main.resume_order(
                req("u-other", "O-RESUME"),
                make_request(path="/api/pay/resume", method="POST", headers=jwt_headers("u-other")),
                db=session,
            )
        )
    assert exc.value.status_code == 404

    ok = asyncio.run(
        main.resume_order(
            req("u-owner", "O-RESUME"),
            make_request(path="/api/pay/resume", method="POST", headers=jwt_headers("u-owner")),
            db=session,
        )
    )
    assert ok["pay_url"].startswith("/api/pay/mock_checkout?order_no=O-RESUME&token=")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            main.resume_order(
                req("u-owner", "O-PAID"),
                make_request(path="/api/pay/resume", method="POST", headers=jwt_headers("u-owner")),
                db=session,
            )
        )
    assert exc.value.status_code == 400


def test_refund_claws_back_tokens_marks_refunded_and_audits(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u-refund")
    _order(session, "O-REFUND", "u-refund")
    assert main.fulfill_order_idempotent(
        session, "O-REFUND", "T-REF", actor="gateway:mock", ip="198.51.100.7"
    ) is True
    assert _balance(session, "u-refund") == 1_250_000
    user = session.query(UserQuota).filter_by(user_id="u-refund").first()
    assert user.tier == "pro"

    out = main.admin_refund_order(
        "O-REFUND",
        main.RefundRequest(reason="用户申请退款", confirm_legacy=True),
        _admin_req(),
        db=session,
    )
    assert out["ok"] is True and out["status"] == "refunded"
    assert out["clawback_tokens"] == 1_200_000
    assert out["token_balance"] == 50_000
    # 批1：退款冲销 entitlement 并重算等级（pro 单退掉后回落 free）
    assert out["tier_unchanged"] is False and out["tier"] == "free"
    order = session.query(PaymentOrder).filter_by(order_no="O-REFUND").first()
    assert order.status == "refunded" and order.refunded_at is not None
    assert order.refund_reason == "用户申请退款"
    session.expire_all()
    assert session.query(UserQuota).filter_by(user_id="u-refund").first().tier == "free"

    logs = session.query(AuditLog).filter_by(action="admin.refund_order").all()
    assert len(logs) == 1 and logs[0].target == "O-REFUND" and logs[0].actor == "admin"
    assert "clawback_tokens=1200000" in logs[0].detail and logs[0].ip == "203.0.113.9"
    paid_logs = session.query(AuditLog).filter_by(action="order.paid", target="O-REFUND").all()
    assert len(paid_logs) == 1 and paid_logs[0].actor == "gateway:mock" and paid_logs[0].ip == "198.51.100.7"

    # 重复退款/未支付订单/不存在订单均拒绝
    with pytest.raises(HTTPException) as exc:
        main.admin_refund_order("O-REFUND", main.RefundRequest(), _admin_req(), db=session)
    assert exc.value.status_code == 400
    _order(session, "O-UNPAID", "u-unpaid")
    with pytest.raises(HTTPException) as exc:
        main.admin_refund_order("O-UNPAID", main.RefundRequest(), _admin_req(), db=session)
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        main.admin_refund_order("NOPE", main.RefundRequest(), _admin_req(), db=session)
    assert exc.value.status_code == 404


def test_refund_clamps_balance_at_zero(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u-low")
    _order(session, "O-LOW", "u-low")
    assert main.fulfill_order_idempotent(session, "O-LOW", "T-LOW") is True
    session.query(UserQuota).filter_by(user_id="u-low").update({"token_balance": 100})
    session.commit()
    out = main.admin_refund_order("O-LOW", main.RefundRequest(confirm_legacy=True), _admin_req(), db=session)
    assert out["clawback_tokens"] == 1_200_000 and out["token_balance"] == 0
    assert _balance(session, "u-low") == 0


def test_admin_list_orders_filters_and_serializes(db_env):
    session = db_env.session
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    _order(session, "L-PAID", "u-l1", status="paid", expire_at=None)
    _order(session, "L-EXP", "u-l2", status="pending", expire_at=past)
    _order(session, "L-OTHER", "u-l3", sku_id="pack_500k", status="failed")

    data = main.admin_list_orders(status="paid", db=session)
    assert data["total"] == 1 and data["orders"][0]["order_no"] == "L-PAID"
    assert data["orders"][0]["status_label"] == "已支付"
    assert data["orders"][0]["created_at"].endswith("+00:00")

    by_user = main.admin_list_orders(user_id="u-l2", db=session)
    assert by_user["total"] == 1 and by_user["orders"][0]["status"] == "closed"
    assert by_user["orders"][0]["status_label"] == "已关闭"

    limited = main.admin_list_orders(limit=1, offset=1, db=session)
    assert limited["total"] == 3 and len(limited["orders"]) == 1

    with pytest.raises(HTTPException) as exc:
        main.admin_list_orders(status="weird", db=session)
    assert exc.value.status_code == 400


def test_admin_reconcile_and_csv_export(db_env):
    session = db_env.session
    _order(session, "R-PAID", "u-r1", amount_fen=1990, status="paid")
    _order(session, "R-REFUND", "u-r2", sku_id="max_monthly", amount_fen=9900, status="refunded")
    _order(session, "R-CLOSED", "u-r3", amount_fen=990, status="closed")
    _order(session, "R-EVIL", user_id_value="=cmd|' /C calc'!A0", sku_id="pack_500k", amount_fen=990, status="paid")

    summary = main.admin_reconcile(db=session)
    assert summary["orders_total"] == 4
    assert summary["by_status"] == {"pending": 0, "paid": 2, "failed": 0, "closed": 1, "refunded": 1}
    assert summary["paid_amount_fen"] == 1990 + 9900 + 990
    assert summary["refunded_amount_fen"] == 9900
    assert summary["net_amount_fen"] == 1990 + 990
    assert summary["by_provider"]["mock"]["orders"] == 4
    assert summary["by_provider"]["mock"]["refunded_amount_fen"] == 9900
    assert summary["by_status"]["closed"] == 1

    exported = main.admin_reconcile_export(db=session)
    assert exported.media_type == "text/csv; charset=utf-8"
    assert 'filename="orders-' in exported.headers["content-disposition"]
    body = exported.body.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(body)))
    assert len(rows) == 4
    by_no = {r["order_no"]: r for r in rows}
    assert by_no["R-PAID"]["status_label"] == "已支付"
    assert by_no["R-REFUND"]["status"] == "refunded"
    # CSV 公式注入防护：以 = 开头的单元格加 ' 前缀
    assert by_no["R-EVIL"]["user_id"] == "'=cmd|' /C calc'!A0"

    with pytest.raises(HTTPException) as exc:
        main.admin_reconcile(date="2026/01/01", db=session)
    assert exc.value.status_code == 400


def test_admin_topup_and_set_tier_write_audit_with_ip(db_env, monkeypatch):
    session = db_env.session
    from app import config as cfg
    # 受信代理链含回环+私网代理时，审计 IP 为链中真实 IP
    monkeypatch.setattr(cfg, "TRUSTED_PROXY_CIDRS", "127.0.0.0/8,10.0.0.0/8")
    main.admin_topup(
        main.TopupRequest(user_id="u-audit", tokens=1234),
        make_request(path="/api/admin/topup", method="POST", headers={"x-forwarded-for": "203.0.113.20, 10.0.0.1"}),
        db=session,
    )
    logs = main.admin_audit(db=session)["logs"]
    assert any(l["action"] == "admin.topup" and l["target"] == "u-audit" and l["ip"] == "203.0.113.20" for l in logs)
    filtered = main.admin_audit(action="admin.topup", limit=1, db=session)["logs"]
    assert len(filtered) == 1 and filtered[0]["detail"].startswith("tokens=1234")
    # 审计详情不得包含密钥
    assert "SECRET" not in str(logs) and "ADMIN_API_KEY" not in str(logs)


def test_summary_endpoint_is_lightweight(db_env):
    session = db_env.session
    assert main.get_my_summary(make_request(), db=session) == {"authenticated": False}
    data = main.get_my_summary(
        make_request(headers=jwt_headers("u-sum"), path="/api/vip/summary"), db=session
    )
    assert data["authenticated"] is True and data["token_balance"] == 50_000
    for heavy in ("recent_usage", "recent_orders", "user_id", "allowed_models"):
        assert heavy not in data
