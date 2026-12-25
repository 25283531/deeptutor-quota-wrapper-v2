"""P0-1 身份边界：JWT 验签、内部签名身份头、去除可伪造兜底。"""

import time

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app import auth_utils as au
from app import main
from tests.helpers import (
    ROOT,
    b64url,
    forged_unsigned_jwt,
    internal_headers,
    jwt_headers,
    load_sitecustomize,
    make_jwt,
    make_request,
)


def test_jwt_signature_and_alg_validation():
    now = int(time.time())
    valid = make_jwt({"sub": "alice", "exp": now + 3600})
    assert au.verify_jwt(valid)["sub"] == "alice"

    tampered = (
        valid.split(".")[0]
        + "."
        + b64url(b'{"sub":"bob","exp":9999999999}')
        + "."
        + valid.split(".")[2]
    )
    assert au.verify_jwt(tampered) is None
    assert au.verify_jwt(make_jwt({"sub": "alice", "exp": now + 3600}, secret="wrong-secret")) is None
    assert au.verify_jwt(make_jwt({"sub": "alice", "exp": now + 3600}, header={"alg": "none"})) is None
    assert au.verify_jwt(make_jwt({"sub": "alice", "exp": now + 3600}, alg="HS512")) is None
    assert au.verify_jwt(make_jwt({"sub": "alice", "exp": now - 3600})) is None
    assert au.verify_jwt(forged_unsigned_jwt()) is None
    assert au.verify_jwt("not-a-jwt") is None


def test_internal_signed_identity_roundtrip_and_tamper():
    token = au.make_internal_identity("alice")
    assert au.verify_internal_identity(token) == "alice"

    parts = token.split(".")
    parts[1] = b64url(b"bob")
    assert au.verify_internal_identity(".".join(parts)) is None

    stale_ts = str(int(time.time()) - 600)
    stale = f"v1.{parts[1]}.{stale_ts}.{parts[3]}.{'0' * 64}"
    assert au.verify_internal_identity(stale) is None
    assert au.verify_internal_identity(token[:-4] + "0000") is None
    assert au.verify_internal_identity("") is None


def test_resolve_authenticated_user_ignores_spoofing_and_accepts_verified():
    now = int(time.time())
    valid = make_jwt({"sub": "alice", "exp": now + 3600})
    forged = forged_unsigned_jwt("bob")

    spoof = make_request(headers={"x-deeptutor-user": "bob", "x-forwarded-user": "bob", "x-user-id": "bob"})
    assert au.resolve_authenticated_user(spoof) is None
    assert au.resolve_authenticated_user(make_request(query=b"user_id=bob")) is None
    assert au.resolve_authenticated_user(make_request(headers={"authorization": f"Bearer {forged}"})) is None
    assert au.resolve_authenticated_user(make_request(headers={"authorization": f"Bearer {valid}"})) == "alice"

    pb_cookie = '{"token":"' + valid + '","model":{"id":"bob"}}'
    assert au.resolve_authenticated_user(make_request(headers={"cookie": f"pb_auth={pb_cookie}"})) == "alice"
    forged_cookie = '{"token":"' + forged + '","model":{"id":"bob"}}'
    assert au.resolve_authenticated_user(make_request(headers={"cookie": f"pb_auth={forged_cookie}"})) is None

    signed = au.make_internal_identity("alice")
    assert au.resolve_authenticated_user(make_request(headers={"x-dt-internal-identity": signed})) == "alice"
    assert au.resolve_authenticated_user(make_request(headers={"x-dt-internal-identity": signed + "bad"})) is None


def _scope(headers=None, query=b"", scope_type="http"):
    return {
        "type": scope_type,
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()],
        "query_string": query,
    }


def test_sitecustomize_verifies_identity_and_strips_spoofed_headers(monkeypatch):
    monkeypatch.setenv("QUOTA_ALLOW_ANONYMOUS", "false")
    sc = load_sitecustomize()
    now = int(time.time())
    valid = make_jwt({"sub": "alice", "exp": now + 3600})
    forged = forged_unsigned_jwt("bob")

    assert sc._extract_user_id_from_scope(_scope({"x-deeptutor-user": "bob", "x-forwarded-user": "bob", "x-user-id": "bob"})) == ""
    assert sc._extract_user_id_from_scope(_scope(query=b"user_id=bob")) == ""
    assert sc._extract_user_id_from_scope(_scope({"authorization": f"Bearer {forged}"})) == ""
    assert sc._extract_user_id_from_scope(_scope({"authorization": f"Bearer {valid}"})) == "alice"
    pb_cookie = '{"token":"' + valid + '","model":{"id":"bob"}}'
    assert sc._extract_user_id_from_scope(_scope({"cookie": f"pb_auth={pb_cookie}"})) == "alice"
    assert sc._extract_user_id_from_scope(_scope({"cookie": "pb_auth=" + forged_cookie_payload(forged)})) == ""

    # 查询 token 仅在 WebSocket 场景可用；HTTP query user_id 一律拒绝
    assert sc._extract_user_id_from_scope(_scope({"authorization": f"Bearer {valid}"}, query=("token=" + valid).encode())) == "alice"
    ws_scope = _scope(query=("token=" + valid).encode(), scope_type="websocket")
    assert sc._extract_user_id_from_scope(ws_scope) == "alice"
    http_scope = _scope(query=("token=" + valid).encode(), scope_type="http")
    assert sc._extract_user_id_from_scope(http_scope) == ""

    s = _scope(
        {
            "x-deeptutor-user": "bob",
            "x-dt-internal-identity": "evil",
            "authorization": f"Bearer {valid}",
        }
    )
    sc._strip_untrusted_headers(s)
    names = [k.decode("latin-1").lower() for k, _ in s["headers"]]
    assert "x-deeptutor-user" not in names and "x-dt-internal-identity" not in names
    assert "authorization" in names

    # 跨模块：overlay 签发的内部身份令牌可被 billing 校验
    assert au.verify_internal_identity(sc._make_identity_token("alice")) == "alice"


def forged_cookie_payload(forged_token: str) -> str:
    return '{"token":"' + forged_token + '","model":{"id":"bob"}}'


def test_vip_me_unauthenticated_minimal_and_ignores_query(db_env):
    session = db_env.session
    resp = main.get_my_quota(make_request(), db=session)
    assert resp["authenticated"] is False
    assert "user_id" not in resp and "token_balance" not in resp and "recent_orders" not in resp

    spoof = make_request(
        headers={"x-deeptutor-user": "bob", "x-forwarded-user": "bob", "x-user-id": "bob"},
        query=b"user_id=bob",
    )
    resp2 = main.get_my_quota(spoof, db=session)
    assert resp2["authenticated"] is False and "user_id" not in resp2

    resp3 = main.get_my_quota(make_request(headers={"authorization": f"Bearer {forged_unsigned_jwt()}"}), db=session)
    assert resp3["authenticated"] is False

    resp4 = main.get_my_quota(make_request(headers=jwt_headers("alice")), db=session)
    assert resp4["authenticated"] is True and resp4["user_id"] == "alice"


def test_pay_create_requires_verified_identity_and_rejects_body_user_id(db_env, monkeypatch):
    session = db_env.session
    with pytest.raises(ValidationError):
        main.CreateOrderRequest.model_validate({"sku_id": "pro_monthly", "user_id": "bob"})

    with pytest.raises(HTTPException) as exc:
        import asyncio

        asyncio.run(main.create_order(main.CreateOrderRequest(sku_id="pro_monthly"), make_request(method="POST"), db=session))
    assert exc.value.status_code == 401

    import asyncio

    out = asyncio.run(
        main.create_order(
            main.CreateOrderRequest(sku_id="pro_monthly"),
            make_request(headers=jwt_headers("alice"), method="POST"),
            db=session,
        )
    )
    assert out["pay_url"].startswith(f"/api/pay/mock_checkout?order_no={out['order_no']}&token=")
    from app.database import PaymentOrder

    order = session.query(PaymentOrder).filter_by(order_no=out["order_no"]).first()
    assert order.user_id == "alice" and order.status == "pending"


def test_internal_endpoints_require_matching_signed_identity(db_env, lease_engine):
    session = db_env.session
    req = make_request(path="/internal/check", method="POST", headers=internal_headers("alice"))
    assert main.require_signed_identity(req, "alice") == "alice"

    with pytest.raises(HTTPException) as exc:
        main.require_signed_identity(make_request(method="POST"), "alice")
    assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as exc:
        main.require_signed_identity(req, "bob")
    assert exc.value.status_code == 403

    # 仅带客户端伪造头、无签名身份头时内部接口必须 403
    forged_req = make_request(
        method="POST",
        headers={"x-deeptutor-user": "alice", "x-forwarded-user": "alice", "x-user-id": "alice"},
    )
    with pytest.raises(HTTPException) as exc:
        main.internal_check(main.CheckRequest(user_id="alice"), forged_req, db=session)
    assert exc.value.status_code == 403


def test_vip_page_debug_box_removed():
    html = (ROOT / "billing-service" / "app" / "static" / "vip.html").read_text(encoding="utf-8")
    assert "fallback-box" not in html and "manual-uid" not in html
    assert "user_id=" not in html
