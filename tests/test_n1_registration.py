"""批N1 注册赠送：开关默认关、邀请/验证码/邮箱验证/赠送池/kill switch/过期。"""

from datetime import datetime, timedelta, timezone

import pytest
import asyncio, json
from urllib.parse import urlencode

from app import config as cfg
from app import main as main_mod
from app import registration as reg
from app.database import (
    EntitlementEvent,
    RegistrationRecord,
    TokenLedger,
    UserQuota,
)

HEADERS = {"x-dt-requested-with": "fetch"}


class _Client:
    def __init__(self, app):
        self.app = app
        self.sent = {}

    def _call(self, method, path, body=None, headers=None):
        if "?" in path:
            path, qs = path.split("?", 1)
            query = qs.encode()
        else:
            query = b""
        raw = json.dumps(body).encode() if body is not None else b""
        hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        if raw:
            hdrs += [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())]
        scope = {"type": "http", "http_version": "1.1", "method": method, "path": path,
                 "raw_path": path.encode(), "query_string": query, "headers": hdrs,
                 "scheme": "http", "server": ("localhost", 80),
                 "client": ("127.0.0.1", 12345), "root_path": ""}
        sent_msgs = []
        state = {"done": False}
        async def receive():
            if not state["done"]:
                state["done"] = True
                return {"type": "http.request", "body": raw, "more_body": False}
            await asyncio.Event().wait()
        async def send(message):
            sent_msgs.append(message)
        asyncio.run(self.app(scope, receive, send))
        status = next(m["status"] for m in sent_msgs if m["type"] == "http.response.start")
        resp_body = b"".join(m.get("body", b"") for m in sent_msgs if m["type"] == "http.response.body")
        return _Resp(status, resp_body)

    def get(self, path):
        return self._call("GET", path)

    def post(self, path, json=None, headers=None):
        return self._call("POST", path, body=json, headers=headers)


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self.text = body.decode(errors="replace")
        self._body = body
    def json(self):
        return json.loads(self._body)


@pytest.fixture()
def client(db_env, monkeypatch):
    monkeypatch.setattr(cfg, "REGISTRATION_ENABLED", True)
    monkeypatch.setattr(cfg, "REGISTRATION_INVITE_CODES", ["invite-1"])
    monkeypatch.setattr(cfg, "REGISTRATION_KILL_SWITCH", False)
    monkeypatch.setattr(cfg, "SIGNUP_BONUS_TOKENS", 50000)
    monkeypatch.setattr(cfg, "SIGNUP_BONUS_DAILY_CAP_TOKENS", 2_500_000)
    monkeypatch.setattr(cfg, "SIGNUP_BONUS_TOTAL_CAP_TOKENS", 0)
    monkeypatch.setattr(cfg, "REGISTRATION_MAX_PER_HOUR", 100)
    sent = {}
    monkeypatch.setattr(reg, "create_upstream_user", lambda email, pw: f"uid-{email.split('@')[0]}")
    monkeypatch.setattr(reg, "send_verification_email", lambda email, token: sent.update({email: token}))
    main_mod.rate_limiter.reset()
    def override_get_db():
        yield db_env.session
    main_mod.app.dependency_overrides[main_mod.get_db] = override_get_db
    c = _Client(main_mod.app)
    c.sent = sent
    c.db = db_env.session
    try:
        yield c
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)


def _register(client, monkeypatch, email="a@example.com", invite="invite-1"):
    monkeypatch.setattr(reg, "captcha_ok", lambda cid, ans: ans == "ABCDE")
    return client.post("/api/register", json={
        "email": email, "password": "password123", "invite_code": invite,
        "captcha_id": "x", "captcha_answer": "ABCDE"}, headers=HEADERS)


def test_disabled_by_default_503(client, monkeypatch):
    monkeypatch.setattr(cfg, "REGISTRATION_ENABLED", False)
    assert client.get("/api/register/captcha").status_code == 503
    assert _register(client, monkeypatch).status_code == 503


def test_config_guard_requires_full_config(monkeypatch):
    monkeypatch.setattr(cfg, "REGISTRATION_ENABLED", True)
    monkeypatch.setattr(cfg, "REGISTRATION_INVITE_CODES", [])
    monkeypatch.setattr(cfg, "DEEPTUTOR_INTERNAL_URL", "")
    monkeypatch.setattr(cfg, "DEEPTUTOR_ADMIN_TOKEN", "")
    monkeypatch.setattr(cfg, "SMTP_HOST", "")
    with pytest.raises(RuntimeError) as exc:
        cfg.validate_runtime_config()
    assert "REGISTRATION_INVITE_CODES" in str(exc.value)
    assert "SMTP_HOST" in str(exc.value)


def test_register_verify_grants_bonus_via_ledger(client, monkeypatch):
    resp = _register(client, monkeypatch)
    assert resp.status_code == 200, resp.text
    token = client.sent["a@example.com"]
    # 验证前无赠送
    db = client.db
    assert db.query(UserQuota).filter_by(user_id="uid-a").first() is None
    resp = client.get(f"/api/register/verify?token={token}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["bonus_tokens"] == 50000
    db.expire_all()
    user = db.query(UserQuota).filter_by(user_id="uid-a").one()
    assert user.token_balance == 50000
    event = db.query(EntitlementEvent).filter_by(event_type="signup_bonus").one()
    assert event.grant_tokens == 50000 and event.expires_at is not None
    ledger = db.query(TokenLedger).filter_by(entry_type="signup_bonus").one()
    assert ledger.weighted_tokens == 50000
    # 重放验证链接无效（token 已清）
    assert client.get(f"/api/register/verify?token={token}").status_code == 400
    # 重复注册幂等拒绝，不双发
    assert _register(client, monkeypatch).status_code == 409
    db.expire_all()
    assert db.query(UserQuota).filter_by(user_id="uid-a").one().token_balance == 50000


def test_bad_invite_and_captcha_rejected(client, monkeypatch):
    assert _register(client, monkeypatch, invite="nope").status_code == 403
    monkeypatch.setattr(reg, "captcha_ok", lambda cid, ans: False)
    resp = client.post(
        "/api/register",
        json={"email": "b@example.com", "password": "password123",
              "invite_code": "invite-1", "captcha_id": "x", "captcha_answer": "ZZZZZ"},
        headers=HEADERS,
    )
    assert resp.status_code == 400


def test_bonus_pool_daily_cap_pending_then_admin_retry(client, monkeypatch):
    monkeypatch.setattr(cfg, "SIGNUP_BONUS_DAILY_CAP_TOKENS", 40000)
    assert _register(client, monkeypatch).status_code == 200
    resp = client.get(f"/api/register/verify?token={client.sent['a@example.com']}")
    assert resp.json()["status"] == "bonus_pending"
    assert resp.json()["bonus_tokens"] == 0
    # 管理员放宽池子后补发
    monkeypatch.setattr(cfg, "SIGNUP_BONUS_DAILY_CAP_TOKENS", 2_500_000)
    resp = client.post(
        "/api/admin/registration/bonus/retry",
        json={"email": "a@example.com"},
        headers={"x-admin-key": cfg.ADMIN_API_KEY},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["granted"] is True


def test_kill_switch_admin_and_env(client, monkeypatch):
    resp = client.post(
        "/api/admin/registration/kill",
        json={"killed": True, "reason": "abuse"},
        headers={"x-admin-key": cfg.ADMIN_API_KEY},
    )
    assert resp.status_code == 200
    assert _register(client, monkeypatch).status_code == 503
    client.post(
        "/api/admin/registration/kill",
        json={"killed": False},
        headers={"x-admin-key": cfg.ADMIN_API_KEY},
    )
    monkeypatch.setattr(cfg, "REGISTRATION_KILL_SWITCH", True)
    assert _register(client, monkeypatch).status_code == 503


def test_auto_kill_on_hourly_cap(client, monkeypatch):
    monkeypatch.setattr(cfg, "REGISTRATION_MAX_PER_HOUR", 1)
    assert _register(client, monkeypatch, email="a@example.com").status_code == 200
    assert _register(client, monkeypatch, email="b@example.com").status_code == 503
    db = client.db
    assert reg.kill_switch_active(db) is True


def test_bonus_expiry_claws_back_unused(client, monkeypatch):
    assert _register(client, monkeypatch).status_code == 200
    client.get(f"/api/register/verify?token={client.sent['a@example.com']}")
    db = client.db
    user = db.query(UserQuota).filter_by(user_id="uid-a").one()
    user.token_balance = 20000  # 已消耗 30000
    event = db.query(EntitlementEvent).filter_by(event_type="signup_bonus").one()
    event.expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    db.commit()
    clawed = reg.expire_signup_bonuses(db, user)
    db.commit()
    assert clawed == 20000
    assert user.token_balance == 0
    assert event.status == "expired"
    # 不重复回收
    assert reg.expire_signup_bonuses(db, user) == 0


def test_upstream_exists_no_bonus(client, monkeypatch):
    def exists(email, pw):
        raise reg.UpstreamExists(email)

    monkeypatch.setattr(reg, "create_upstream_user", exists)
    assert _register(client, monkeypatch).status_code == 409
    db = client.db
    assert db.query(RegistrationRecord).count() == 0


def test_captcha_one_time():
    cid, svg = reg.new_captcha()
    assert "<svg" in svg
    assert reg.captcha_ok(cid, "wrong") is False
    # 一次性：错误尝试后即失效
    assert reg.captcha_ok(cid, "wrong") is False
