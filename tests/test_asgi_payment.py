"""审计 H-3/H-6 热修：支付接口经 ASGI 层测试骨架 + mock 一次性 HMAC。

H-6 骨架先行：不经 TestClient/httpx（conftest 注入 httpx 桩），直接以
ASGI scope 调用 app，覆盖 mock 收银台/回调全链路；H2 再扩全量接口。
"""

import asyncio
from urllib.parse import urlencode

import pytest

from app import config as cfg
from app import main, payment
from app.database import PaymentOrder, UserQuota


async def _asgi_call(app, method, path, query=b"", body=b"", headers=None):
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if body:
        hdrs.append((b"content-length", str(len(body)).encode()))
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "headers": hdrs,
        "scheme": "http",
        "server": ("localhost", 80),
        "client": ("127.0.0.1", 12345),
        "root_path": "",
    }
    sent = []
    received = False

    async def receive():
        # 只回一次 http.request，之后阻塞等待断开（FileResponse 会并发
        # 监听 disconnect，重复回 http.request 会触发 Starlette 报错）
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    resp_headers = {
        k.decode().lower(): v.decode()
        for m in sent
        if m["type"] == "http.response.start"
        for k, v in m.get("headers", [])
    }
    resp_body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return status, resp_headers, resp_body


@pytest.fixture()
def asgi_app(db_env):
    def override_get_db():
        yield db_env.session

    main.app.dependency_overrides[main.get_db] = override_get_db
    try:
        yield main.app
    finally:
        main.app.dependency_overrides.pop(main.get_db, None)


def _add_order(session, no, amount=1990, user="u-asgi"):
    order = PaymentOrder(
        order_no=no, user_id=user, sku_id="pro_monthly", title="t",
        amount_fen=amount, provider="mock", status="pending",
    )
    session.add(order)
    session.commit()
    return order


def _balance(session, user):
    row = session.query(UserQuota).filter_by(user_id=user).first()
    return row.token_balance if row else None


def test_mock_checkout_and_notify_via_asgi(asgi_app, db_env):
    session = db_env.session
    _add_order(session, "ASGI-1")
    token = payment.make_mock_token("ASGI-1", 1990)

    status, _, body = asyncio.run(_asgi_call(
        asgi_app, "GET", "/api/pay/mock_checkout",
        query=urlencode({"order_no": "ASGI-1", "token": token}).encode(),
    ))
    assert status == 200
    assert b'name="token"' in body and token.encode() in body

    form = urlencode({"order_no": "ASGI-1", "token": token}).encode()
    status, headers, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/notify/mock", body=form,
        headers={"content-type": "application/x-www-form-urlencoded"},
    ))
    assert status == 303
    assert headers["location"] == "/vip?paid=ASGI-1"
    session.expire_all()
    assert session.query(PaymentOrder).filter_by(order_no="ASGI-1").first().status == "paid"
    balance_after = _balance(session, "u-asgi")
    assert balance_after > 50_000  # 注册赠送 + 月卡发放

    # 重放同一 token：拒绝且不二次发卡
    status, _, body = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/notify/mock", body=form,
        headers={"content-type": "application/x-www-form-urlencoded"},
    ))
    assert status == 400 and body == b"fail"
    session.expire_all()
    assert _balance(session, "u-asgi") == balance_after


def test_mock_notify_without_or_with_wrong_token_rejected(asgi_app, db_env):
    session = db_env.session
    _add_order(session, "ASGI-2")
    _add_order(session, "ASGI-3", amount=9900)

    cases = [
        {"order_no": "ASGI-2"},  # 无签名
        {"order_no": "ASGI-2", "token": "garbage"},
        # token 绑定其他订单
        {"order_no": "ASGI-2", "token": payment.make_mock_token("ASGI-3", 9900)},
        # token 绑定金额不匹配
        {"order_no": "ASGI-2", "token": payment.make_mock_token("ASGI-2", 1)},
        # 过期 token
        {"order_no": "ASGI-2", "token": payment.make_mock_token("ASGI-2", 1990, ttl_seconds=-1)},
    ]
    for form_dict in cases:
        status, _, body = asyncio.run(_asgi_call(
            asgi_app, "POST", "/api/pay/notify/mock",
            body=urlencode(form_dict).encode(),
            headers={"content-type": "application/x-www-form-urlencoded"},
        ))
        assert status == 400 and body == b"fail", form_dict
    session.expire_all()
    assert session.query(PaymentOrder).filter_by(order_no="ASGI-2").first().status == "pending"
    assert _balance(session, "u-asgi") is None

    # 收银台无 token / 错 token 拒绝
    for query in ({"order_no": "ASGI-2"}, {"order_no": "ASGI-2", "token": "x.y.z"}):
        status, _, _ = asyncio.run(_asgi_call(
            asgi_app, "GET", "/api/pay/mock_checkout",
            query=urlencode(query).encode(),
        ))
        assert status == 403


def test_mock_public_exposure_guard(monkeypatch):
    """H-3：公网可达 + mock 组合启动拒绝；localhost 开发可用。"""
    monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", "mock")
    monkeypatch.setattr(cfg, "ALLOW_MOCK_PAYMENTS", True)
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "http://localhost")

    # compose 默认通配 SITE_ADDRESS + 端口映射 -> 拒绝
    monkeypatch.setattr(cfg, "SITE_ADDRESS", ":80")
    monkeypatch.setattr(cfg, "HTTP_PORT", "80")
    monkeypatch.setattr(cfg, "HTTPS_PORT", "443")
    assert cfg.public_exposure_reasons()
    assert cfg.mock_payments_allowed() is False
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()

    # 真实域名 SITE_ADDRESS -> 拒绝
    monkeypatch.setattr(cfg, "SITE_ADDRESS", "shop.example.org")
    assert cfg.mock_payments_allowed() is False
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()

    # localhost 开发 -> 放行
    monkeypatch.setattr(cfg, "SITE_ADDRESS", "localhost")
    assert cfg.public_exposure_reasons() == []
    assert cfg.mock_payments_allowed() is True
    cfg.validate_runtime_config()

    # 非 compose 直跑（SITE_ADDRESS 未设置）只看 PUBLIC_BASE_URL
    monkeypatch.setattr(cfg, "SITE_ADDRESS", "")
    assert cfg.mock_payments_allowed() is True


def test_env_example_defaults_cannot_receive_mock_publicly(monkeypatch):
    """默认配置（.env.example）无法对外收 mock。"""
    from tests.helpers import ROOT

    env = {}
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    assert env["ALLOW_MOCK_PAYMENTS"] == "false"
    assert env["SITE_ADDRESS"] == "localhost"

    monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", env["PAYMENT_PROVIDER"])
    monkeypatch.setattr(cfg, "ALLOW_MOCK_PAYMENTS", env["ALLOW_MOCK_PAYMENTS"] == "true")
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", env["PUBLIC_BASE_URL"])
    monkeypatch.setattr(cfg, "SITE_ADDRESS", env["SITE_ADDRESS"])
    monkeypatch.setattr(cfg, "HTTP_PORT", env["HTTP_PORT"])
    monkeypatch.setattr(cfg, "HTTPS_PORT", env["HTTPS_PORT"])
    assert cfg.mock_payments_allowed() is False
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()


# ---------- H1 核心路径经 ASGI（建单幂等/回调/迟到入队/resume 拒绝） ----------

def _json_body(body):
    import json as _json
    return _json.loads(body.decode("utf-8"))


def test_create_order_idempotent_via_asgi(asgi_app, db_env):
    from tests.helpers import jwt_headers

    headers = {"content-type": "application/json",
               "idempotency-key": "asgi-idem-1", **jwt_headers("u-asgi-create")}
    body = b'{"sku_id": "pack_500k"}'
    status, _, resp = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/create", body=body, headers=headers))
    assert status == 200
    first = _json_body(resp)
    assert first["order_no"].startswith("DT") and "mock_checkout" in first["pay_url"]

    # 同 key 重放返回原订单，不新建
    status, _, resp = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/create", body=body, headers=headers))
    assert status == 200
    replay = _json_body(resp)
    assert replay["order_no"] == first["order_no"]
    assert replay.get("idempotent_replay") is True
    db_env.session.expire_all()
    assert db_env.session.query(PaymentOrder).filter_by(
        user_id="u-asgi-create").count() == 1

    # 同 key 不同 SKU 冲突 409
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/create",
        body=b'{"sku_id": "pro_monthly"}', headers=headers))
    assert status == 409


def test_late_payment_queue_via_asgi(asgi_app, db_env):
    from datetime import datetime, timedelta, timezone

    from app.database import LatePaymentCase

    session = db_env.session
    order = _add_order(session, "ASGI-LATE")
    order.expire_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    session.commit()
    token = payment.make_mock_token("ASGI-LATE", 1990)
    form = urlencode({"order_no": "ASGI-LATE", "token": token}).encode()
    status, headers, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/notify/mock", body=form,
        headers={"content-type": "application/x-www-form-urlencoded"}))
    assert status == 303  # 入队后确认，停网关重试
    session.expire_all()
    order = session.query(PaymentOrder).filter_by(order_no="ASGI-LATE").first()
    assert order.status == "closed" and order.late_payment_status == "queued"
    assert session.query(LatePaymentCase).filter_by(
        order_no="ASGI-LATE", status="queued").count() == 1
    assert _balance(session, "u-asgi") is None  # 未自动履约


def test_resume_provider_mismatch_via_asgi(asgi_app, db_env):
    from datetime import datetime, timedelta, timezone

    from tests.helpers import jwt_headers

    session = db_env.session
    order = _add_order(session, "ASGI-RESUME")
    order.provider = "epay"  # 建单通道与当前配置 mock 不一致
    order.expire_at = datetime.now(timezone.utc) + timedelta(minutes=60)
    session.commit()
    status, _, resp = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/resume",
        body=b'{"order_no": "ASGI-RESUME"}',
        headers={"content-type": "application/json", **jwt_headers("u-asgi")}))
    assert status == 409
    assert "重新下单" in _json_body(resp)["detail"]
