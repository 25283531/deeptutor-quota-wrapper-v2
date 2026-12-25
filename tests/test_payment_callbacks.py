"""P0-4a 支付回调：签名/金额/商户号/通道绑定、已支付单校验先于幂等、协议口径。"""

import asyncio
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException

from app import config as cfg
from app import main, payment
from app.database import PaymentOrder, UserQuota
from tests.helpers import (
    jwt_headers,
    make_request,
    signed_epay_params,
    signed_xunhu_params,
)


def add_order(session, no, provider, amount, uid, sku="pro_monthly", status="pending"):
    order = PaymentOrder(
        order_no=no,
        user_id=uid,
        sku_id=sku,
        title="测试商品",
        amount_fen=amount,
        provider=provider,
        status=status,
    )
    session.add(order)
    session.commit()
    return order


def balance(session, uid):
    session.expire_all()
    row = session.query(UserQuota).filter(UserQuota.user_id == uid).first()
    return row.token_balance if row else None


def get_order(session, no):
    session.expire_all()
    return session.query(PaymentOrder).filter_by(order_no=no).first()


def post_form(path, form):
    return make_request(path=path, method="POST", form=form)


def epay_call(session, params=None, method="POST"):
    if method == "GET":
        req = make_request(
            path="/api/pay/notify/epay",
            method="GET",
            query=urlencode(params or {}).encode("ascii"),
        )
    else:
        req = post_form("/api/pay/notify/epay", params or {})
    return asyncio.run(main.epay_notify(req, db=session))


def xunhu_call(session, params):
    return asyncio.run(main.xunhu_notify(post_form("/api/pay/notify/xunhu", params), db=session))


def test_epay_valid_callback_grants_and_is_idempotent(db_env):
    session = db_env.session
    add_order(session, "EP-1", "epay", 2990, "u-ep")

    resp = epay_call(session, signed_epay_params("EP-1", money="29.90"))
    assert resp.status_code == 200 and resp.body == b"success"
    assert resp.headers.get("content-type", "").startswith("text/plain")
    assert get_order(session, "EP-1").status == "paid"
    assert get_order(session, "EP-1").trade_no == "E-TRADE-1"
    assert balance(session, "u-ep") == 1_250_000  # 50k 初始 + 120 万 pro 月卡

    again = epay_call(session, signed_epay_params("EP-1", money="29.90", trade_no="E-TRADE-1"))
    assert again.status_code == 200 and again.body == b"success"
    assert balance(session, "u-ep") == 1_250_000


def test_epay_tampered_amount_rejected_even_when_paid(db_env):
    session = db_env.session
    add_order(session, "EP-PAID", "epay", 2990, "u-paid")
    assert epay_call(session, signed_epay_params("EP-PAID")).status_code == 200
    paid_balance = balance(session, "u-paid")

    # 签名合法但金额被改为 0.01：已支付订单也必须 fail，不能被幂等分支吞成 success
    resp = epay_call(session, signed_epay_params("EP-PAID", money="0.01"))
    assert resp.status_code == 400 and resp.body == b"fail"
    assert balance(session, "u-paid") == paid_balance


def test_epay_pending_rejects_bad_amount_merchant_sign_unknown_and_status(db_env):
    session = db_env.session
    add_order(session, "EP-2", "epay", 2990, "u-ep2")

    bad_amount = epay_call(session, signed_epay_params("EP-2", money="0.01", trade_no="E2"))
    assert bad_amount.status_code == 400 and bad_amount.body == b"fail"
    assert get_order(session, "EP-2").status == "pending" and balance(session, "u-ep2") is None

    bad_pid = epay_call(session, signed_epay_params("EP-2", pid="9999"))
    assert bad_pid.status_code == 400 and get_order(session, "EP-2").status == "pending"

    bad_sign = signed_epay_params("EP-2")
    bad_sign["sign"] = bad_sign["sign"][:-2] + "00"
    assert epay_call(session, bad_sign).status_code == 400
    assert get_order(session, "EP-2").status == "pending"

    unknown = epay_call(session, signed_epay_params("NO-SUCH-ORDER"))
    assert unknown.status_code == 400 and unknown.body == b"fail"

    non_success = epay_call(session, signed_epay_params("EP-2", trade_status="WAIT_BUYER_PAY"))
    assert non_success.status_code == 400
    assert get_order(session, "EP-2").status == "pending"


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_epay_get_and_post_query_callback(db_env, method):
    session = db_env.session
    add_order(session, f"EP-{method}", "epay", 2990, f"u-ep-{method}")
    resp = epay_call(session, signed_epay_params(f"EP-{method}", trade_no=f"E-{method}"), method=method)
    assert resp.status_code == 200 and resp.body == b"success"
    assert get_order(session, f"EP-{method}").status == "paid"

    add_order(session, f"EP-BAD-{method}", "epay", 2990, f"u-ep-bad-{method}")
    resp_bad = epay_call(
        session,
        signed_epay_params(f"EP-BAD-{method}", money="0.01"),
        method=method,
    )
    assert resp_bad.status_code == 400 and resp_bad.body == b"fail"
    assert get_order(session, f"EP-BAD-{method}").status == "pending"


def test_epay_cannot_pay_xunhu_or_mock_orders(db_env):
    session = db_env.session
    add_order(session, "XH-X", "xunhu", 9900, "u-xh-x", sku="max_monthly")
    resp = epay_call(session, signed_epay_params("XH-X", money="99.00"))
    assert resp.status_code == 400 and get_order(session, "XH-X").status == "pending"

    add_order(session, "MK-X", "mock", 2990, "u-mk-x")
    resp2 = epay_call(session, signed_epay_params("MK-X", money="29.90"))
    assert resp2.status_code == 400 and get_order(session, "MK-X").status == "pending"


def test_xunhu_valid_callback_and_validation(db_env):
    session = db_env.session
    add_order(session, "XH-1", "xunhu", 9900, "u-xh1", sku="max_monthly")

    ok = xunhu_call(session, signed_xunhu_params("XH-1", total_fee="99.00"))
    assert ok.status_code == 200 and ok.body == b"success"
    assert get_order(session, "XH-1").status == "paid"
    assert balance(session, "u-xh1") == 8_050_000

    # 已支付订单金额被篡改仍拒绝
    wrong_paid = xunhu_call(session, signed_xunhu_params("XH-1", total_fee="0.01"))
    assert wrong_paid.status_code == 400 and wrong_paid.body == b"fail"
    assert balance(session, "u-xh1") == 8_050_000

    add_order(session, "XH-2", "xunhu", 9900, "u-xh2", sku="max_monthly")
    assert xunhu_call(session, signed_xunhu_params("XH-2", appid="other-appid")).status_code == 400
    assert xunhu_call(session, signed_xunhu_params("XH-2", total_fee="9.90")).status_code == 400
    assert xunhu_call(session, signed_xunhu_params("XH-2", status="WP")).status_code == 400
    bad_hash = signed_xunhu_params("XH-2")
    bad_hash["hash"] = "0" * 32
    assert xunhu_call(session, bad_hash).status_code == 400
    assert xunhu_call(session, signed_xunhu_params("NO-SUCH")).status_code == 400
    assert get_order(session, "XH-2").status == "pending"

    add_order(session, "EP-X", "epay", 2990, "u-ep-x")
    assert xunhu_call(session, signed_xunhu_params("EP-X", total_fee="29.90")).status_code == 400
    assert get_order(session, "EP-X").status == "pending"


def test_mock_callback_provider_binding(db_env, monkeypatch):
    session = db_env.session
    add_order(session, "MK-1", "mock", 2990, "u-mk")
    resp = asyncio.run(
        main.mock_notify(
            post_form("/api/pay/notify/mock",
                      {"order_no": "MK-1", "token": payment.make_mock_token("MK-1", 2990)}),
            db=session,
        )
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/vip?paid=MK-1"
    assert get_order(session, "MK-1").status == "paid"

    add_order(session, "EP-NOT-MOCK", "epay", 2990, "u-ep-nm")
    resp2 = asyncio.run(
        main.mock_notify(post_form("/api/pay/notify/mock", {"order_no": "EP-NOT-MOCK"}), db=session)
    )
    assert resp2.status_code == 400 and resp2.body == b"fail"
    assert get_order(session, "EP-NOT-MOCK").status == "pending"

    monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", "epay")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(main.mock_notify(post_form("/api/pay/notify/mock", {"order_no": "MK-1"}), db=session))
    assert exc.value.status_code == 404


def test_notify_routes_protocol_methods():
    epay_route = next(r for r in main.app.routes if getattr(r, "path", "") == "/api/pay/notify/epay")
    xunhu_route = next(r for r in main.app.routes if getattr(r, "path", "") == "/api/pay/notify/xunhu")
    assert {"GET", "POST"}.issubset(set(epay_route.methods))
    assert set(xunhu_route.methods) == {"POST"}
    mock_route = next(r for r in main.app.routes if getattr(r, "path", "") == "/api/pay/notify/mock")
    assert set(mock_route.methods) == {"POST"}


def test_create_order_marks_failed_on_gateway_error(db_env, monkeypatch):
    session = db_env.session
    add_order(session, "SHOULD-NOT-EXIST", "mock", 2990, "u-unrelated")

    async def boom(*args, **kwargs):
        raise RuntimeError("gateway unavailable")

    monkeypatch.setattr(main, "create_payment_url", boom)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            main.create_order(
                main.CreateOrderRequest(sku_id="pro_monthly"),
                make_request(path="/api/pay/create", method="POST", headers=jwt_headers("alice-fail")),
                db=session,
            )
        )
    assert exc.value.status_code == 500
    failed_orders = session.query(PaymentOrder).filter_by(user_id="alice-fail").all()
    assert len(failed_orders) == 1 and failed_orders[0].status == "failed"
