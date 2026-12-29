"""P0-2 启动配置守卫、密钥校验、mock 隔离与网关限制。"""

import asyncio

import pytest
import yaml
from fastapi import HTTPException

from app import config as cfg
from app import main
from app import payment
from app.database import PaymentOrder
from tests.helpers import ROOT, make_request

SECRET_NAMES = [
    "INTERNAL_API_SECRET",
    "ADMIN_API_KEY",
    "DEEPTUTOR_JWT_SECRET",
    "LITELLM_MASTER_KEY",
    "UPSTREAM_OPENAI_API_KEY",
    "EPAY_KEY",
    "XUNHU_APPID",
    "XUNHU_APPSECRET",
]
PLACEHOLDER = {
    "INTERNAL_API_SECRET": "change-me-to-a-strong-random-secret",
    "ADMIN_API_KEY": "change-me-to-an-admin-key",
    "DEEPTUTOR_JWT_SECRET": "change-me-deeptutor-jwt-secret",
    "LITELLM_MASTER_KEY": "sk-deeptutor-local-proxy-key",
    "UPSTREAM_OPENAI_API_KEY": "sk-your-upstream-api-key",
    "EPAY_KEY": "your-epay-md5-key",
    "XUNHU_APPID": "your-xunhu-appid",
    "XUNHU_APPSECRET": "your-xunhu-appsecret",
    "EPAY_API_URL": "https://pay.example.com/submit.php",
}


def test_valid_baseline_passes_guard():
    cfg.validate_runtime_config()


@pytest.mark.parametrize("name", SECRET_NAMES + ["EPAY_API_URL"])
def test_placeholder_empty_and_short_values_rejected(monkeypatch, name):
    # 占位值
    monkeypatch.setattr(cfg, name, PLACEHOLDER.get(name, "your-placeholder-value-1234567890"))
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    # 空值
    monkeypatch.setattr(cfg, name, "")
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    # 过短（<24）
    monkeypatch.setattr(cfg, name, "shortvalue123")
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()


def test_epay_url_requires_http_and_min_length(monkeypatch):
    monkeypatch.setattr(cfg, "EPAY_API_URL", "ftp://pay.realgateway.com/submit.php")
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    monkeypatch.setattr(cfg, "EPAY_API_URL", "https://a.cn/p")
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()


def test_provider_rules(monkeypatch):
    monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", "")
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()

    monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", "unknown")
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()

    monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", "mock")
    monkeypatch.setattr(cfg, "ALLOW_MOCK_PAYMENTS", False)
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    assert cfg.mock_payments_allowed() is False

    monkeypatch.setattr(cfg, "ALLOW_MOCK_PAYMENTS", True)
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "https://shop.example.org")
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    assert cfg.mock_payments_allowed() is False

    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "http://localhost")
    cfg.validate_runtime_config()
    assert cfg.mock_payments_allowed() is True

    monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", "epay")
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "http://localhost")
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "https://shop.example.org")
    # 公网可达必须配置管理员白名单（H-5），配置后才放行
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    monkeypatch.setattr(cfg, "ADMIN_ALLOWED_CIDRS", "127.0.0.1/32")
    cfg.validate_runtime_config()

    monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", "xunhu")
    cfg.validate_runtime_config()


def test_epay_requires_pid(monkeypatch):
    monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", "epay")
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "https://shop.example.org")
    monkeypatch.setattr(cfg, "EPAY_PID", "")
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()


def test_lease_ttl_guard(monkeypatch):
    monkeypatch.setattr(cfg, "LEASE_TTL_SECONDS", 10)
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()


def test_startup_fails_fast_on_placeholder(monkeypatch):
    monkeypatch.setattr(cfg, "INTERNAL_API_SECRET", "change-me-to-a-strong-random-secret")
    with pytest.raises(RuntimeError):
        main.on_startup()


def test_verify_internal_and_admin_fail_closed(monkeypatch):
    secret = cfg.INTERNAL_API_SECRET
    admin = cfg.ADMIN_API_KEY
    main.verify_internal(secret)
    with pytest.raises(HTTPException) as exc:
        main.verify_internal(None)
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        main.verify_internal("wrong")
    assert exc.value.status_code == 403

    monkeypatch.setattr(main, "INTERNAL_API_SECRET", "")
    with pytest.raises(HTTPException) as exc:
        main.verify_internal(secret)
    assert exc.value.status_code == 403
    monkeypatch.setattr(main, "INTERNAL_API_SECRET", secret)

    req = make_request(path="/api/admin/topup", method="POST")
    assert main.verify_admin(req, admin) is None
    with pytest.raises(HTTPException) as exc:
        main.verify_admin(req, "wrong")
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        main.verify_admin(req, None)
    assert exc.value.status_code == 403
    monkeypatch.setattr(main, "ADMIN_API_KEY", "")
    with pytest.raises(HTTPException) as exc:
        main.verify_admin(req, admin)
    assert exc.value.status_code == 403
    monkeypatch.setattr(main, "ADMIN_API_KEY", admin)

    monkeypatch.setattr(cfg, "ADMIN_ALLOWED_CIDRS", "10.0.0.0/8")
    with pytest.raises(HTTPException) as exc:
        main.verify_admin(req, admin)
    assert exc.value.status_code == 403
    inside = make_request(path="/api/admin/topup", method="POST")
    inside.scope["client"] = ("10.1.2.3", 1234)
    assert main.verify_admin(inside, admin) is None


def _add_order(session, no, provider="mock", amount=2990):
    order = PaymentOrder(
        order_no=no,
        user_id="u-mock",
        sku_id="pro_monthly",
        title="t",
        amount_fen=amount,
        provider=provider,
        status="pending",
    )
    session.add(order)
    session.commit()
    return order


def test_mock_checkout_guards_and_html_escaping(db_env, monkeypatch):
    session = db_env.session
    evil = PaymentOrder(
        order_no="DT-EVIL",
        user_id="<script>alert(1)</script>",
        sku_id="pro_monthly",
        title="<img src=x onerror=alert(1)>",
        amount_fen=2990,
        provider="mock",
        status="pending",
    )
    session.add(evil)
    session.commit()

    html = main.mock_checkout_page(
        "DT-EVIL", token=payment.make_mock_token("DT-EVIL", 2990), db=session
    )
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html and "<img" not in html

    evil.status = "paid"
    session.commit()
    with pytest.raises(HTTPException) as exc:
        main.mock_checkout_page("DT-EVIL", db=session)
    assert exc.value.status_code == 400

    # 未显式允许 mock / 非 localhost / 非 mock 通道时一律 404
    monkeypatch.setattr(cfg, "ALLOW_MOCK_PAYMENTS", False)
    with pytest.raises(HTTPException) as exc:
        main._ensure_mock_allowed()
    assert exc.value.status_code == 404
    monkeypatch.setattr(cfg, "ALLOW_MOCK_PAYMENTS", True)
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "https://shop.example.org")
    with pytest.raises(HTTPException) as exc:
        main._ensure_mock_allowed()
    assert exc.value.status_code == 404
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(cfg, "PAYMENT_PROVIDER", "epay")
    with pytest.raises(HTTPException) as exc:
        main.mock_checkout_page("DT-EVIL", db=session)
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        main._ensure_mock_allowed()
    assert exc.value.status_code == 404


def test_create_payment_url_mock_guard_and_relative_url(monkeypatch):
    monkeypatch.setattr(payment, "PAYMENT_PROVIDER", "mock")
    monkeypatch.setattr(cfg, "ALLOW_MOCK_PAYMENTS", False)
    with pytest.raises(ValueError):
        asyncio.run(payment.create_payment_url("DT1", "t", 990))
    monkeypatch.setattr(cfg, "ALLOW_MOCK_PAYMENTS", True)
    out = asyncio.run(payment.create_payment_url("DT1", "t", 990))
    assert out["provider"] == "mock"
    assert out["pay_url"].startswith("/api/pay/mock_checkout?order_no=DT1&token=")


def test_compose_secrets_required_and_anonymous_default_false():
    raw = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    yaml.safe_load(raw)
    for var in [
        "INTERNAL_API_SECRET",
        "ADMIN_API_KEY",
        "LITELLM_MASTER_KEY",
        "UPSTREAM_OPENAI_API_KEY",
        "PAYMENT_PROVIDER",
    ]:
        assert f"${{{var}:?" in raw, f"compose missing required check for {var}"
    # 渠道参数 compose 可选（disabled 不放假密钥），非 disabled 由启动守卫全查
    for var in ["EPAY_API_URL", "EPAY_KEY", "XUNHU_APPID", "XUNHU_APPSECRET"]:
        assert f"${{{var}:-}}" in raw, f"compose channel var {var} should be optional"
    assert "QUOTA_ALLOW_ANONYMOUS:-false" in raw
    assert "ALLOW_MOCK_PAYMENTS:-false" in raw


def test_env_example_and_caddy_admin_restriction():
    env_raw = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "QUOTA_ALLOW_ANONYMOUS=false" in env_raw
    assert "ALLOW_MOCK_PAYMENTS=false" in env_raw  # H-3 默认安全侧
    assert "SITE_ADDRESS=localhost" in env_raw
    assert "DEEPTUTOR_JWT_SECRET=" in env_raw
    caddy = (ROOT / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    # 批N3 必修 6：公网面管理路径无条件 403，不按 private_ranges 放行
    assert "remote_ip private_ranges" not in caddy
    assert "respond 403" in caddy
