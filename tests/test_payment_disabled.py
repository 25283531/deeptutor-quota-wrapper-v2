"""PAYMENT_PROVIDER=disabled（部署第一层支付关闭）：渠道可留空但占位启动拒绝/验签恒 False、
create/resume 503+审计不建单、notify 验签后入迟到队列不履约
（伪造验签失败拒绝）、注册赠送可关、me 正常。"""

import asyncio
from urllib.parse import urlencode

import pytest

from app import config as cfg
from app import main, payment
from app.database import AuditLog, LatePaymentCase, PaymentOrder, UserQuota
from tests.helpers import jwt_headers, signed_epay_params, signed_xunhu_params
from tests.test_asgi_payment import _asgi_call


@pytest.fixture()
def disabled_cfg(monkeypatch):
    monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", "disabled")
    monkeypatch.setattr(cfg, "ALLOW_MOCK_PAYMENTS", False)
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "http://250886.xyz:18080")
    monkeypatch.setattr(cfg, "ADMIN_ALLOWED_CIDRS", "127.0.0.1/32")
    return monkeypatch


@pytest.fixture()
def asgi_app(db_env):
    def override_get_db():
        yield db_env.session

    main.app.dependency_overrides[main.get_db] = override_get_db
    try:
        yield main.app
    finally:
        main.app.dependency_overrides.pop(main.get_db, None)


def test_guard_disabled_skips_channel_secrets(disabled_cfg, monkeypatch):
    for name in ("EPAY_KEY", "XUNHU_APPID", "XUNHU_APPSECRET",
                 "EPAY_API_URL", "EPAY_PID"):
        monkeypatch.setattr(cfg, name, "")
    cfg.validate_runtime_config()  # 无渠道密钥也放行
    assert cfg.payments_disabled() is True
    assert cfg.mock_payments_allowed() is False


@pytest.mark.parametrize("name,value", [
    ("EPAY_KEY", "your-epay-md5-key"),
    ("XUNHU_APPID", "your-xunhu-appid"),
    ("XUNHU_APPSECRET", "your-xunhu-appsecret"),
    ("EPAY_API_URL", "https://pay.example.com/submit.php"),
    ("EPAY_PID", "your-epay-pid"),
    ("EPAY_KEY", "short-key"),
    ("XUNHU_APPSECRET", "short-secret"),
])
def test_guard_disabled_rejects_placeholder_channel_values(
        disabled_cfg, monkeypatch, name, value):
    """disabled 双渠道仍查：参数可留空，但占位/弱值启动拒绝。
    .env.example 的 your-* 为公开值，留存即可伪造已验签回调。"""
    for field in ("EPAY_KEY", "XUNHU_APPID", "XUNHU_APPSECRET",
                  "EPAY_API_URL", "EPAY_PID"):
        monkeypatch.setattr(cfg, field, "")
    monkeypatch.setattr(cfg, name, value)
    with pytest.raises(RuntimeError, match=name):
        cfg.validate_runtime_config()


def test_verify_placeholder_merchant_secret_always_false(monkeypatch):
    """纵深防御：即便绕过启动守卫，占位/弱商户密钥验签恒 False，
    用公开占位密钥正确签名的伪造回调也不得通过（双渠道）。"""
    monkeypatch.setattr(cfg, "EPAY_KEY", "your-epay-md5-key")
    forged = signed_epay_params("DT-PLACEHOLDER", money="19.90")
    assert payment.verify_epay_callback(forged) is False
    monkeypatch.setattr(cfg, "EPAY_KEY", "short-key")
    forged = signed_epay_params("DT-PLACEHOLDER", money="19.90")
    assert payment.verify_epay_callback(forged) is False

    monkeypatch.setattr(cfg, "XUNHU_APPSECRET", "your-xunhu-appsecret")
    forged = signed_xunhu_params("DT-PLACEHOLDER", total_fee="19.90")
    assert payment.verify_xunhu_callback(forged) is False
    monkeypatch.setattr(cfg, "XUNHU_APPSECRET", "short-secret")
    forged = signed_xunhu_params("DT-PLACEHOLDER", total_fee="19.90")
    assert payment.verify_xunhu_callback(forged) is False


def test_guard_disabled_rejects_mock_switch_and_local_url(disabled_cfg, monkeypatch):
    monkeypatch.setattr(cfg, "ALLOW_MOCK_PAYMENTS", True)
    with pytest.raises(RuntimeError, match="ALLOW_MOCK_PAYMENTS=false"):
        cfg.validate_runtime_config()
    monkeypatch.setattr(cfg, "ALLOW_MOCK_PAYMENTS", False)
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "http://localhost:18080")
    with pytest.raises(RuntimeError, match="PUBLIC_BASE_URL"):
        cfg.validate_runtime_config()


def test_guard_epay_xunhu_still_check_both_channels(monkeypatch):
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "https://shop.example.org")
    monkeypatch.setattr(cfg, "ADMIN_ALLOWED_CIDRS", "127.0.0.1/32")
    for provider in ("epay", "xunhu"):
        monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", provider)
        monkeypatch.setattr(cfg, "XUNHU_APPSECRET", "")
        with pytest.raises(RuntimeError):
            cfg.validate_runtime_config()
        monkeypatch.setattr(cfg, "XUNHU_APPSECRET", "f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1")
        monkeypatch.setattr(cfg, "EPAY_API_URL", "")
        with pytest.raises(RuntimeError):
            cfg.validate_runtime_config()
        monkeypatch.setattr(cfg, "EPAY_API_URL",
                            "https://pay.realgateway.com/submit.php")
        cfg.validate_runtime_config()


def test_create_payment_url_disabled_rejected():
    with pytest.raises(ValueError, match="disabled"):
        asyncio.run(payment.create_payment_url("DT1", "t", 990,
                                               provider="disabled"))


def test_create_resume_503_audit_no_order_via_asgi(asgi_app, db_env, disabled_cfg):
    headers = {"content-type": "application/json", **jwt_headers("u-disabled")}
    status, _, body = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/create",
        body=b'{"sku_id": "pack_500k"}', headers=headers))
    assert status == 503
    assert "充值暂未开放" in body.decode()

    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/resume",
        body=b'{"order_no": "DT-NONE"}', headers=headers))
    assert status == 503

    db_env.session.expire_all()
    assert db_env.session.query(PaymentOrder).count() == 0
    audits = (db_env.session.query(AuditLog)
              .filter_by(action="pay.disabled_rejected").all())
    assert len(audits) == 2
    assert {a.detail.split()[0] for a in audits} == {"via=create", "via=resume"}
    assert all(a.actor == "u-disabled" for a in audits)


def test_notify_signed_queued_not_fulfilled_via_asgi(
        asgi_app, db_env, disabled_cfg):
    """disabled 期真实渠道回调：验签照常，已验签成功回调入迟到队列
    回 success 止重试、不自动履约；不得一刀切 503 丢弃已支付事实。"""
    session = db_env.session
    for order_no, provider in (("DT-DIS-EPAY", "epay"), ("DT-DIS-XUNHU", "xunhu")):
        session.add(PaymentOrder(
            order_no=order_no, user_id="u-disabled", sku_id="pro_monthly",
            title="t", amount_fen=1990, provider=provider, status="pending",
            grant_tokens=1_200_000, snapshot_tier="pro", snapshot_tier_days=30))
    session.commit()

    cases = [
        ("/api/pay/notify/epay",
         urlencode(signed_epay_params("DT-DIS-EPAY", money="19.90")).encode()),
        ("/api/pay/notify/xunhu",
         urlencode(signed_xunhu_params(
             "DT-DIS-XUNHU", total_fee="19.90")).encode()),
    ]
    for path, body in cases:
        status, _, resp = asyncio.run(_asgi_call(
            asgi_app, "POST", path, body=body,
            headers={"content-type": "application/x-www-form-urlencoded"}))
        assert status == 200 and resp == b"success", path
        # 重放同一已验签回调：幂等入队确认，不双入队不履约
        status, _, resp = asyncio.run(_asgi_call(
            asgi_app, "POST", path, body=body,
            headers={"content-type": "application/x-www-form-urlencoded"}))
        assert status == 200 and resp == b"success", path

    session.expire_all()
    for order_no in ("DT-DIS-EPAY", "DT-DIS-XUNHU"):
        order = session.query(PaymentOrder).filter_by(order_no=order_no).first()
        assert order.status == "closed"  # 关停期关闭防续付双付
        assert order.late_payment_status == "queued"
        assert order.trade_no
    cases_rows = session.query(LatePaymentCase).all()
    assert len(cases_rows) == 2
    assert {c.status for c in cases_rows} == {"queued"}
    assert {c.paid_amount_fen for c in cases_rows} == {1990}
    # 不自动履约：无用户建档/发额度
    assert session.query(UserQuota).filter_by(user_id="u-disabled").first() is None
    audits = (session.query(AuditLog)
              .filter_by(action="pay.late_payment_queued").all())
    assert audits and all("reason=payments_disabled" in a.detail for a in audits)


def test_notify_forged_signature_rejected_via_asgi(
        asgi_app, db_env, disabled_cfg):
    """伪造/无签名回调验签失败拒绝+审计，不入队不履约（与 disabled
    一刀切拒绝的区别：拒绝理由是验签失败）。mock 非真实渠道 404。"""
    session = db_env.session
    session.add(PaymentOrder(
        order_no="DT-DIS-FORGE", user_id="u-disabled", sku_id="pro_monthly",
        title="t", amount_fen=1990, provider="epay", status="pending"))
    session.commit()

    forged = signed_epay_params("DT-DIS-FORGE", money="19.90")
    forged["sign"] = "0" * 32
    status, _, resp = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/notify/epay",
        body=urlencode(forged).encode(),
        headers={"content-type": "application/x-www-form-urlencoded"}))
    assert status == 400 and resp == b"fail"

    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/notify/mock",
        body=urlencode({"order_no": "DT-DIS-FORGE", "token": "x"}).encode(),
        headers={"content-type": "application/x-www-form-urlencoded"}))
    assert status == 404

    session.expire_all()
    order = session.query(PaymentOrder).filter_by(order_no="DT-DIS-FORGE").first()
    assert order.status == "pending" and order.trade_no is None
    assert session.query(LatePaymentCase).count() == 0
    audit = (session.query(AuditLog)
             .filter_by(action="pay.callback_rejected", target="DT-DIS-FORGE")
             .first())
    assert audit is not None and "reason=bad_signature" in audit.detail


def test_signup_bonus_can_be_disabled(db_env, monkeypatch):
    """注册赠送实测可关闭：SIGNUP_BONUS_TOKENS=0 新建档余额 0；
    默认口径 50000；负数启动守卫拒绝。"""
    monkeypatch.setattr(cfg, "SIGNUP_BONUS_TOKENS", 0)
    user = main.get_or_create_user(db_env.session, "u-no-bonus")
    assert user.token_balance == 0
    monkeypatch.setattr(cfg, "SIGNUP_BONUS_TOKENS", 50_000)
    user2 = main.get_or_create_user(db_env.session, "u-with-bonus")
    assert user2.token_balance == 50_000
    # 已建档用户不追溯
    again = main.get_or_create_user(db_env.session, "u-no-bonus")
    assert again.token_balance == 0
    monkeypatch.setattr(cfg, "SIGNUP_BONUS_TOKENS", -1)
    with pytest.raises(RuntimeError, match="SIGNUP_BONUS_TOKENS"):
        cfg.validate_runtime_config()


def test_vip_me_and_mock_checkout_in_disabled(asgi_app, db_env, disabled_cfg):
    headers = jwt_headers("u-disabled-me")
    status, _, body = asyncio.run(_asgi_call(
        asgi_app, "GET", "/api/vip/me", headers=headers))
    assert status == 200
    assert b'"authenticated":true' in body.replace(b" ", b"")

    # mock 收银台不可达（404），不因 disabled 暴露
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "GET", "/api/pay/mock_checkout",
        query=urlencode({"order_no": "DT-X", "token": "x"}).encode()))
    assert status == 404


def test_disabled_refused_when_real_orders_exist(db_env, disabled_cfg):
    """disabled 仅从未启用真实支付可用：已有 epay/xunhu 订单启动拒绝，
    开启后只能 A/B 关停；无真实订单（mock/空库）放行。"""
    main._assert_disabled_never_enabled(db_env.session)  # 空库放行
    db_env.session.add(PaymentOrder(
        order_no="DT-MOCK-ONLY", user_id="u", sku_id="pro_monthly",
        title="t", amount_fen=1990, provider="mock", status="paid"))
    db_env.session.commit()
    main._assert_disabled_never_enabled(db_env.session)
    db_env.session.add(PaymentOrder(
        order_no="DT-REAL-1", user_id="u", sku_id="pro_monthly",
        title="t", amount_fen=1990, provider="epay", status="closed"))
    db_env.session.commit()
    with pytest.raises(RuntimeError, match="仅限从未启用真实支付"):
        main._assert_disabled_never_enabled(db_env.session)


def test_notify_reject_audit_sampling_and_body_limit(
        asgi_app, db_env, disabled_cfg, monkeypatch):
    """notify 防刷：超 body 上限 413；伪造回调拒绝审计采样落库
    （每窗口上限条数），超出计数、下一窗口首条带 suppressed 汇总。"""
    main._callback_reject_audit_state.clear()
    forged = signed_epay_params("DT-FLOOD", money="19.90")
    forged["sign"] = "0" * 32
    body = urlencode(forged).encode()
    total = main._CALLBACK_REJECT_AUDIT_LIMIT + 5
    for _ in range(total):
        status, _, resp = asyncio.run(_asgi_call(
            asgi_app, "POST", "/api/pay/notify/epay", body=body,
            headers={"content-type": "application/x-www-form-urlencoded"}))
        assert status == 400 and resp == b"fail"
    db_env.session.expire_all()
    audits = (db_env.session.query(AuditLog)
              .filter_by(action="pay.callback_rejected").all())
    assert len(audits) == main._CALLBACK_REJECT_AUDIT_LIMIT
    assert all("reason=bad_signature" in a.detail for a in audits)

    # 窗口过期后首条落库并汇总被抑制条数
    key = ("epay", "bad_signature")
    start, count, suppressed = main._callback_reject_audit_state[key]
    assert suppressed == 5
    main._callback_reject_audit_state[key] = (
        start - main._CALLBACK_REJECT_AUDIT_WINDOW - 1, count, suppressed)
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/notify/epay", body=body,
        headers={"content-type": "application/x-www-form-urlencoded"}))
    assert status == 400
    db_env.session.expire_all()
    audits = (db_env.session.query(AuditLog)
              .filter_by(action="pay.callback_rejected").all())
    assert len(audits) == main._CALLBACK_REJECT_AUDIT_LIMIT + 1
    assert any("suppressed=5" in a.detail for a in audits)

    # body 超上限 413（不进验签）
    monkeypatch.setattr(cfg, "PAYMENT_CALLBACK_MAX_BODY_BYTES", 1024)
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/notify/epay", body=b"x" * 2048,
        headers={"content-type": "application/x-www-form-urlencoded"}))
    assert status == 413
    main._callback_reject_audit_state.clear()
