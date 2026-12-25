"""批H2 身份/租约硬化 + H1 仍 open 三项关闭 + ASGI 全权限冒烟矩阵（H-6）。"""

import asyncio
import json
import time
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException

from app import auth_utils as au
from app import config as cfg
from app import main
from app.database import AuditLog
from tests.fakes import FakeAsyncClient, FakeResponse
from tests.helpers import (
    internal_headers,
    jwt_headers,
    load_quota_callback,
    load_sitecustomize,
    make_jwt,
    make_request,
)
from tests.test_asgi_payment import _asgi_call


@pytest.fixture()
def asgi_app(db_env, monkeypatch):
    monkeypatch.setattr(main, "SessionLocal", db_env.Session)
    main._internal_nonces.clear()

    def override_get_db():
        yield db_env.session

    main.app.dependency_overrides[main.get_db] = override_get_db
    try:
        yield main.app
    finally:
        main.app.dependency_overrides.pop(main.get_db, None)


def _signed_internal(uid, path, payload):
    body = json.dumps(payload, separators=(",", ":")).encode()
    ts = str(int(time.time()))
    nonce = f"nonce-{time.time_ns()}"
    sig = main.internal_request_signature(
        main.INTERNAL_API_SECRET, "POST", path, body, ts, nonce)
    headers = {
        "content-type": "application/json",
        "x-internal-secret": main.INTERNAL_API_SECRET,
        "x-dt-timestamp": ts,
        "x-dt-nonce": nonce,
        "x-dt-signature": sig,
        **internal_headers(uid),
    }
    return body, headers


# ---------- 1 fail-closed ----------
def test_sitecustomize_billing_unreachable_fail_closed(monkeypatch):
    import sys
    import types

    fake_httpx = types.ModuleType("httpx")

    class BoomClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            raise RuntimeError("connection refused")

    fake_httpx.AsyncClient = BoomClient
    fake_httpx.Client = BoomClient
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    sc = load_sitecustomize()
    allowed, reason = asyncio.run(sc._check_quota_pre_request("alice"))
    assert allowed is False and "暂不可用" in reason

    # 守卫路径拒绝、非模型页不受影响
    downstream = []

    async def app(scope, receive, send):
        downstream.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = sc.QuotaContextASGIMiddleware(app)
    now = int(time.time())
    token = make_jwt({"sub": "alice", "exp": now + 3600})

    async def call(path):
        sent = []
        scope = {"type": "http", "method": "POST", "path": path,
                 "headers": [(b"authorization", f"Bearer {token}".encode())],
                 "query_string": b""}
        await mw(scope, lambda: None, lambda m: sent.append(m) or asyncio.sleep(0))
        return sent

    sent = asyncio.run(call("/api/chat"))
    assert sent[0]["status"] == 402 and downstream == []
    sent = asyncio.run(call("/api/settings"))
    assert sent[0]["status"] == 200 and downstream == ["/api/settings"]


def test_litellm_pre_call_billing_unreachable_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("DEDUCT_DEAD_LETTER_PATH", str(tmp_path / "dl.jsonl"))
    qc = load_quota_callback(monkeypatch, FakeAsyncClient)
    cb = qc.DeepTutorQuotaCallback()
    FakeAsyncClient.reset(scripted=[RuntimeError("down")])
    data = {"model": "tutor-fast", "messages": [],
            "proxy_server_request": {"headers": {
                "X-DT-Internal-Identity": qc._make_identity_token("alice")}}}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(cb.async_pre_call_hook(None, None, data, "completion"))
    assert exc.value.status_code == 503


def test_metadata_untrusted_not_billing_basis(monkeypatch, tmp_path):
    monkeypatch.setenv("DEDUCT_DEAD_LETTER_PATH", str(tmp_path / "dl.jsonl"))
    qc = load_quota_callback(monkeypatch, FakeAsyncClient)
    cb = qc.DeepTutorQuotaCallback()
    # 伪造 metadata dt_user_id（无签名）+ metadata headers 均不作计费依据
    FakeAsyncClient.reset()
    asyncio.run(cb.async_log_success_event(
        {"model": "tutor-fast",
         "metadata": {"dt_user_id": "victim", "dt_lease_id": "L",
                      "headers": {"X-DT-Internal-Identity":
                                  qc._make_identity_token("victim")}}},
        type("R", (), {"id": "r1", "model": "tutor-fast",
                       "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                 "total_tokens": 2}, "choices": []})(),
        None, None))
    assert FakeAsyncClient.calls == []


# ---------- 2 租约续期 ----------
def test_lease_refresh_loop_and_stop(monkeypatch, tmp_path):
    monkeypatch.setenv("DEDUCT_DEAD_LETTER_PATH", str(tmp_path / "dl.jsonl"))
    monkeypatch.setenv("LEASE_REFRESH_INTERVAL_SECONDS", "0.05")
    qc = load_quota_callback(monkeypatch, FakeAsyncClient)
    cb = qc.DeepTutorQuotaCallback()
    FakeAsyncClient.reset(scripted=[FakeResponse(200, {"refreshed": True})] * 10)

    async def run():
        cb._start_lease_refresh("alice", "LEASE-9")
        await asyncio.sleep(0.18)
        cb._stop_lease_refresh("LEASE-9")
        await asyncio.sleep(0.02)

    asyncio.run(run())
    refresh_calls = [c for c in FakeAsyncClient.calls
                     if c["url"].endswith("/internal/refresh_slot")]
    assert len(refresh_calls) >= 2
    assert all(c["json"]["lease_id"] == "LEASE-9" for c in refresh_calls)
    assert all("X-DT-Signature" in c["headers"] for c in refresh_calls)


# ---------- 3/5 管理员真实IP + XFF可信代理 ----------
def test_admin_real_ip_and_xff_spoof(db_env, monkeypatch):
    monkeypatch.setattr(main, "SessionLocal", db_env.Session)
    monkeypatch.setattr(cfg, "ADMIN_ALLOWED_CIDRS", "")
    monkeypatch.setattr(cfg, "TRUSTED_PROXY_CIDRS", "127.0.0.0/8")
    admin = cfg.ADMIN_API_KEY
    # 直连公网伪造 XFF=127.0.0.1 不生效，真实 IP 公网被拒+审计
    req = make_request(path="/api/admin/topup", method="POST",
                       headers={"x-forwarded-for": "127.0.0.1"})
    req.scope["client"] = ("198.51.100.7", 1234)
    with pytest.raises(HTTPException) as exc:
        main.verify_admin(req, admin)
    assert exc.value.status_code == 403
    db_env.session.expire_all()
    logs = db_env.session.query(AuditLog).filter_by(action="admin.rejected").all()
    assert logs and logs[-1].ip == "198.51.100.7"
    # 经受信代理的公网真实 IP 同样被拒（空 allowlist 仅私网/回环）
    req2 = make_request(path="/api/admin/topup", method="POST",
                        headers={"x-forwarded-for": "203.0.113.5"})
    with pytest.raises(HTTPException):
        main.verify_admin(req2, admin)
    # allowlist 命中真实 IP 放行；伪造链首不影响
    monkeypatch.setattr(cfg, "ADMIN_ALLOWED_CIDRS", "203.0.113.0/24")
    req3 = make_request(path="/api/admin/topup", method="POST",
                        headers={"x-forwarded-for": "1.2.3.4, 203.0.113.5"})
    assert main.verify_admin(req3, admin) is None


# ---------- 4 JWT exp/iss/aud/单claim ----------
def test_jwt_exp_required_and_iss_aud(monkeypatch):
    now = int(time.time())
    assert au.verify_jwt(make_jwt({"sub": "alice"})) is None
    assert au.verify_jwt(make_jwt({"sub": "alice", "exp": str(now + 3600)})) is None
    assert au.verify_jwt(make_jwt({"sub": "alice", "exp": now + 3600})) is not None
    monkeypatch.setattr(cfg, "DEEPTUTOR_JWT_ISSUER", "deeptutor")
    monkeypatch.setattr(cfg, "DEEPTUTOR_JWT_AUDIENCE", "billing")
    assert au.verify_jwt(make_jwt({"sub": "a", "exp": now + 60})) is None
    assert au.verify_jwt(make_jwt(
        {"sub": "a", "exp": now + 60, "iss": "deeptutor", "aud": ["x", "billing"]})) is not None
    assert au.verify_jwt(make_jwt(
        {"sub": "a", "exp": now + 60, "iss": "evil", "aud": "billing"})) is None
    # overlay 同口径（env 注入后重载）
    monkeypatch.setenv("DEEPTUTOR_JWT_ISSUER", "deeptutor")
    monkeypatch.setenv("DEEPTUTOR_JWT_AUDIENCE", "billing")
    sc = load_sitecustomize()
    assert sc._uid_from_jwt(make_jwt({"sub": "a", "exp": now + 60})) == ""
    assert sc._uid_from_jwt(make_jwt(
        {"sub": "a", "exp": now + 60, "iss": "deeptutor", "aud": "billing"})) == "a"
    assert sc._uid_from_jwt(make_jwt({"sub": "a"})) == ""


# ---------- 6 重放防护 / 9 ASGI 矩阵（内部） ----------
def test_internal_replay_protection_via_asgi(asgi_app, db_env, lease_engine):
    payload = {"user_id": "u-replay", "acquire_slot": True, "lease_id": "LR1"}
    body, headers = _signed_internal("u-replay", "/internal/check", payload)
    status, _, resp = asyncio.run(_asgi_call(
        asgi_app, "POST", "/internal/check", body=body, headers=headers))
    assert status == 200 and json.loads(resp)["allowed"] is True
    # 同 nonce 重放拒绝
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/internal/check", body=body, headers=headers))
    assert status == 403
    # 仅密钥无签名拒绝
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/internal/check", body=body,
        headers={"content-type": "application/json",
                 "x-internal-secret": main.INTERNAL_API_SECRET,
                 **internal_headers("u-replay")}))
    assert status == 403
    # 篡改 body 签名失效
    body2, headers2 = _signed_internal("u-replay", "/internal/check", payload)
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/internal/check",
        body=body2.replace(b"LR1", b"LR2"), headers=headers2))
    assert status == 403
    # 过期时间戳拒绝
    body3, headers3 = _signed_internal("u-replay", "/internal/check", payload)
    headers3["x-dt-timestamp"] = str(int(time.time()) - 10000)
    headers3["x-dt-signature"] = main.internal_request_signature(
        main.INTERNAL_API_SECRET, "POST", "/internal/check", body3,
        headers3["x-dt-timestamp"], headers3["x-dt-nonce"])
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/internal/check", body=body3, headers=headers3))
    assert status == 403
    # refresh_slot 签名调用续期
    rbody, rheaders = _signed_internal(
        "u-replay", "/internal/refresh_slot",
        {"user_id": "u-replay", "lease_id": "LR1"})
    status, _, resp = asyncio.run(_asgi_call(
        asgi_app, "POST", "/internal/refresh_slot", body=rbody, headers=rheaders))
    assert status == 200 and json.loads(resp)["refreshed"] is True


# ---------- 7 非ASCII头 ----------
def test_non_ascii_identity_header_safe():
    # 非 ASCII uid 经 b64url 令牌安全承载
    token = au.make_internal_identity("用户甲")
    assert token.isascii() and au.verify_internal_identity(token) == "用户甲"
    # 原始非 ASCII 头拒绝不崩
    assert au.verify_internal_identity("用户甲.token") is None
    # 线上非 ASCII 字节经 latin-1 解码为 mojibake（非 ASCII 字符），须拒绝
    for name in ("authorization", "x-dt-internal-identity"):
        req = make_request()
        req.scope["headers"] = [(name.encode(), "Bearer ".encode() + "用户甲".encode("utf-8"))]
        assert au.resolve_authenticated_user(req) is None


# ---------- 8 金额格式强制 ----------
def test_amount_format_strict():
    ok = {"19.90": 1990, "19.9": 1990, "0.01": 1, "100": 10000, 19: 1900}
    for value, fen in ok.items():
        assert main._parse_amount_fen(value) == fen, value
    bad = ["19.999", "-19.90", "+19.90", "1e2", "19,90", "019.90", ".90",
           "19.", "１９.９０", " 19.90x", "", None, True, 19.9, "99999999999"]
    for value in bad:
        assert main._parse_amount_fen(value) is None, value


# ---------- 10 敞口公式+上限 ----------
def test_exposure_formula_and_cap(monkeypatch):
    # 最高并发 15 × 单请求最大输出 32000 × 最高倍率 2.0 = 960000
    assert cfg.exposure_tokens_per_user() == 960_000
    assert cfg.worst_overdraft_tokens() == 960_000 - cfg.MIN_BALANCE_THRESHOLD_TOKENS
    monkeypatch.setattr(cfg, "MAX_EXPOSURE_TOKENS_PER_USER", 1000)
    with pytest.raises(RuntimeError) as exc:
        cfg.validate_runtime_config()
    assert "敞口" in str(exc.value)


def test_min_balance_threshold_blocks_acquire(db_env, lease_engine):
    session = db_env.session
    user = main.get_or_create_user(session, "u-low")
    user.token_balance = cfg.MIN_BALANCE_THRESHOLD_TOKENS - 1
    session.commit()
    req = make_request(path="/internal/check", method="POST",
                       headers=internal_headers("u-low"))
    result = main.internal_check(
        main.CheckRequest(user_id="u-low", acquire_slot=True), req, db=session)
    assert result["allowed"] is False


def test_max_tokens_clamped(monkeypatch, tmp_path):
    monkeypatch.setenv("DEDUCT_DEAD_LETTER_PATH", str(tmp_path / "dl.jsonl"))
    qc = load_quota_callback(monkeypatch, FakeAsyncClient)
    cb = qc.DeepTutorQuotaCallback()
    FakeAsyncClient.reset(scripted=[FakeResponse(
        200, {"allowed": True, "lease_id": "L"})])
    data = {"model": "tutor-fast", "messages": [], "max_tokens": 999999,
            "proxy_server_request": {"headers": {
                "X-DT-Internal-Identity": qc._make_identity_token("alice")}}}
    asyncio.run(cb.async_pre_call_hook(None, None, data, "completion"))
    assert data["max_tokens"] == qc.MAX_SINGLE_REQUEST_OUTPUT_TOKENS
    cb._stop_lease_refresh("L")


# ---------- H1 open 三项 ----------
def test_create_order_generic_error(db_env, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("gateway secret detail xyz")

    monkeypatch.setattr(main, "create_payment_url", boom)
    req = make_request(path="/api/pay/create", method="POST",
                       headers=jwt_headers("u-generic"))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(main.create_order(
            main.CreateOrderRequest(sku_id="pack_500k"), req, db=db_env.session))
    assert exc.value.status_code == 500
    assert "xyz" not in exc.value.detail and "暂不可用" in exc.value.detail


def test_callback_body_limit_413_audit(asgi_app, db_env):
    big = urlencode({"out_trade_no": "X", "pad": "a" * 20000}).encode()
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/notify/epay", body=big,
        headers={"content-type": "application/x-www-form-urlencoded"}))
    assert status == 413
    db_env.session.expire_all()
    logs = db_env.session.query(AuditLog).filter_by(
        action="pay.callback_rejected").all()
    assert any("body_too_large" in (l.detail or "") for l in logs)
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/notify/xunhu", body=big,
        headers={"content-type": "application/x-www-form-urlencoded"}))
    assert status == 413


def test_csrf_cookie_write(asgi_app, db_env):
    now = int(time.time())
    cookie = f"access_token={make_jwt({'sub': 'u-csrf', 'exp': now + 3600})}"
    body = b'{"sku_id": "pack_500k"}'
    # cookie 鉴权无自定义头 -> 403
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/create", body=body,
        headers={"content-type": "application/json", "cookie": cookie}))
    assert status == 403
    # 跨站 Origin -> 403
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/create", body=body,
        headers={"content-type": "application/json", "cookie": cookie,
                 "x-dt-requested-with": "fetch",
                 "origin": "https://evil.example", "host": "localhost"}))
    assert status == 403
    # 同源 + 自定义头 -> 200
    status, _, resp = asyncio.run(_asgi_call(
        asgi_app, "POST", "/api/pay/create", body=body,
        headers={"content-type": "application/json", "cookie": cookie,
                 "x-dt-requested-with": "fetch",
                 "origin": "http://localhost", "host": "localhost"}))
    assert status == 200 and json.loads(resp)["order_no"]


# ---------- 9 ASGI 全权限冒烟矩阵 ----------
def test_asgi_permission_matrix(asgi_app, db_env, monkeypatch):
    monkeypatch.setattr(cfg, "ADMIN_ALLOWED_CIDRS", "")
    monkeypatch.setattr(cfg, "TRUSTED_PROXY_CIDRS", "127.0.0.0/8")
    user = jwt_headers("u-matrix")
    admin = {"x-admin-key": cfg.ADMIN_API_KEY}

    cases = [
        ("GET", "/health", {}, 200),
        ("GET", "/api/vip/skus", {}, 200),
        ("GET", "/api/admin/orders", {}, 403),
        ("GET", "/api/admin/orders", user, 403),
        ("GET", "/api/admin/orders", admin, 200),
        ("GET", "/api/admin/audit", admin, 200),
        ("GET", "/api/admin/reconcile", {}, 403),
        ("POST", "/api/admin/topup", user, 403),
        ("POST", "/internal/check", {}, 403),
        ("POST", "/internal/deduct", admin, 403),
        ("POST", "/api/pay/create", {}, 401),
    ]
    for method, path, headers, want in cases:
        body = (b'{"sku_id": "pack_500k"}' if path == "/api/pay/create"
                else b'{"user_id": "x", "tokens": 1}') if method == "POST" else b""
        status, _, _ = asyncio.run(_asgi_call(
            asgi_app, method, path, body=body,
            headers={"content-type": "application/json", **headers}))
        assert status == want, (method, path, status, want)

    # 普通用户 /api/vip/me 与管理员 key 冒充用户
    status, _, resp = asyncio.run(_asgi_call(
        asgi_app, "GET", "/api/vip/me", headers=user))
    assert status == 200 and json.loads(resp)["authenticated"] is True
    status, _, resp = asyncio.run(_asgi_call(
        asgi_app, "GET", "/api/vip/me", headers=admin))
    assert json.loads(resp)["authenticated"] is False
    # 管理员经受信代理的公网真实 IP 被拒
    status, _, _ = asyncio.run(_asgi_call(
        asgi_app, "GET", "/api/admin/orders",
        headers={**admin, "x-forwarded-for": "203.0.113.9"}))
    assert status == 403
