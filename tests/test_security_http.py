"""P1-8 安全与体验回归：限速、安全响应头/CSP、Caddy 路由、移动端与静态资源约束。"""

import asyncio
import re

import pytest
from fastapi.responses import PlainTextResponse

from app import config as cfg
from app import main
from app.rate_limit import (
    RULES,
    RateLimiter,
    client_ip_from_headers,
    rate_limiter,
    rule_for_path,
)
from tests.helpers import ROOT, make_request


def test_rate_limiter_window_and_retry_after():
    limiter = RateLimiter()
    ok1, _ = limiter.hit("k", 2, 60)
    ok2, _ = limiter.hit("k", 2, 60)
    ok3, retry = limiter.hit("k", 2, 60)
    assert (ok1, ok2, ok3) == (True, True, False)
    assert retry >= 1
    # 不同 key 独立计数
    ok4, _ = limiter.hit("other", 2, 60)
    assert ok4 is True
    limiter.reset()
    assert limiter.hit("k", 1, 60)[0] is True


def test_rate_limit_rules_and_client_ip():
    assert rule_for_path("/api/pay/notify/epay") == "notify"
    assert rule_for_path("/api/pay/notify/mock") == "notify"
    assert rule_for_path("/api/pay/create") == "pay"
    assert rule_for_path("/api/pay/resume") == "pay"
    assert rule_for_path("/api/pay/mock_checkout") == "pay"
    assert rule_for_path("/api/admin/topup") == "admin"
    assert rule_for_path("/api/admin/orders/X/refund") == "admin"
    assert rule_for_path("/api/vip/me") == "vip"
    assert rule_for_path("/api/vip/summary") == "vip"
    assert rule_for_path("/vip") == "page"
    assert rule_for_path("/vip/vip.js") == "page"
    assert rule_for_path("/internal/check") is None
    assert rule_for_path("/health") is None
    assert RULES["pay"][0] <= RULES["notify"][0]

    # 受信代理链（批H2）：直连为受信代理时剥离链尾受信地址取真实 IP；
    # 直连非受信时伪造 XFF 不生效
    trusted = "172.16.0.0/12,10.0.0.0/8"
    assert client_ip_from_headers({"x-forwarded-for": "203.0.113.1, 10.0.0.1"}, "172.18.0.2", trusted) == "203.0.113.1"
    assert client_ip_from_headers({"x-forwarded-for": "203.0.113.1"}, "198.51.100.7", trusted) == "198.51.100.7"
    assert client_ip_from_headers({"x-forwarded-for": "1.2.3.4, 203.0.113.1"}, "172.18.0.2", trusted) == "203.0.113.1"
    assert client_ip_from_headers({}, "172.18.0.2") == "172.18.0.2"
    assert client_ip_from_headers({}, "") == "unknown"


def test_security_headers_function_and_csp():
    resp = main.apply_security_headers(PlainTextResponse("<html></html>", media_type="text/html"), "/vip", "https")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert "strict-origin-when-cross-origin" in resp.headers["referrer-policy"]
    assert "camera=()" in resp.headers["permissions-policy"]
    assert "max-age=31536000" in resp.headers["strict-transport-security"]
    assert resp.headers["cache-control"] == "no-store"
    csp = resp.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "'unsafe-eval'" not in csp

    http_resp = main.apply_security_headers(
        PlainTextResponse("<html></html>", media_type="text/html"), "/api/pay/mock_checkout", "http"
    )
    assert "strict-transport-security" not in http_resp.headers
    assert http_resp.headers["cache-control"] == "no-store"
    assert "content-security-policy" in http_resp.headers

    api_resp = main.apply_security_headers(
        PlainTextResponse('{"ok":true}', media_type="application/json"), "/api/vip/me", "http"
    )
    assert api_resp.headers["cache-control"] == "no-store"
    assert "content-security-policy" not in api_resp.headers

    js_resp = main.apply_security_headers(
        PlainTextResponse("//", media_type="application/javascript"), "/vip/widget.js", "http"
    )
    assert js_resp.headers["cache-control"] == "no-cache"

    html_csp = main.HTML_CSP
    assert "'unsafe-inline'" not in html_csp.split("script-src")[1].split(";")[0]


def test_http_guard_middleware_applies_headers_and_429(monkeypatch):
    rate_limiter.reset()
    try:
        async def call_next(request):
            return PlainTextResponse("ok", media_type="text/html")

        req = make_request(
            path="/vip",
            headers={"x-forwarded-for": "203.0.113.50", "x-forwarded-proto": "https"},
        )
        resp = asyncio.run(main.http_guard(req, call_next))
        assert resp.status_code == 200
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert "strict-transport-security" in resp.headers
        assert "content-security-policy" in resp.headers
        assert resp.headers["cache-control"] == "no-store"

        # /api/pay/create 限 30 次/分钟；同一 IP 第 31 次返回 429 + Retry-After
        for _ in range(30):
            ok, _, _ = rate_limiter.check_request("POST", "/api/pay/create", "203.0.113.51")
            assert ok is True
        req2 = make_request(
            path="/api/pay/create",
            method="POST",
            headers={"x-forwarded-for": "203.0.113.51"},
        )
        blocked = asyncio.run(main.http_guard(req2, call_next))
        assert blocked.status_code == 429
        assert "retry-after" in blocked.headers
        assert blocked.headers["x-content-type-options"] == "nosniff"

        # 回调通道被限流时返回纯文本 fail
        for _ in range(RULES["notify"][0]):
            rate_limiter.check_request("POST", "/api/pay/notify/epay", "203.0.113.52")
        req3 = make_request(
            path="/api/pay/notify/epay",
            method="POST",
            headers={"x-forwarded-for": "203.0.113.52"},
        )
        blocked_notify = asyncio.run(main.http_guard(req3, call_next))
        assert blocked_notify.status_code == 429
        assert blocked_notify.body == b"fail"

        # 允许关闭限速开关（例如压测/网关已限流场景）
        monkeypatch.setattr(main, "RATE_LIMIT_ENABLED", False)
        for _ in range(35):
            rate_limiter.check_request("POST", "/api/pay/create", "203.0.113.51")
        req4 = make_request(
            path="/api/pay/create",
            method="POST",
            headers={"x-forwarded-for": "203.0.113.51"},
        )
        allowed = asyncio.run(main.http_guard(req4, call_next))
        assert allowed.status_code == 200
    finally:
        rate_limiter.reset()


def test_order_ttl_config_guard(monkeypatch):
    monkeypatch.setattr(cfg, "ORDER_TTL_MINUTES", 0)
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    monkeypatch.setattr(cfg, "ORDER_TTL_MINUTES", 1441)
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    monkeypatch.setattr(cfg, "ORDER_TTL_MINUTES", 30)
    cfg.validate_runtime_config()


def test_caddy_security_headers_and_explicit_vip_routes():
    caddy = (ROOT / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert "X-Content-Type-Options nosniff" in caddy
    assert "Referrer-Policy strict-origin-when-cross-origin" in caddy
    assert "-Server" in caddy
    assert "handle /vip {" in caddy and "handle /vip/* {" in caddy
    assert "handle /vip*" not in caddy
    assert "remote_ip private_ranges" not in caddy and "respond 403" in caddy


def test_vip_frontend_static_assets_hardening():
    static = ROOT / "billing-service" / "app" / "static"
    html = (static / "vip.html").read_text(encoding="utf-8")
    js = (static / "vip.js").read_text(encoding="utf-8")
    css = (static / "vip.css").read_text(encoding="utf-8")
    widget = (static / "widget.js").read_text(encoding="utf-8")

    # vip.html：无内联脚本、无内联事件、移动端 viewport、表格包裹与可访问性语义
    assert 'name="viewport"' in html
    assert '<script src="/vip/vip.js" defer></script>' in html
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)
    assert "onclick=" not in html
    assert "user_id=" not in html and "fallback-box" not in html
    assert 'class="table-wrap"' in html and 'tabindex="0"' in html
    assert "<caption>" in html and 'scope="col"' in html
    assert 'aria-live="polite"' in html and "skip-link" in html
    assert "/vip/vip.css" in html

    # vip.js：全部用 DOM/textContent 渲染，无 innerHTML 数据拼接，处理支付回跳与状态轮询
    assert "innerHTML" not in js
    assert "textContent" in js and "createElement" in js
    assert "URLSearchParams" in js and 'params.get("paid")' in js
    assert "/api/pay/resume" in js and "/api/pay/create" in js
    assert "pageshow" in js and "visibilitychange" in js
    assert "AbortController" in js and "retry-skus" in js and "retry-quota" in js
    assert "onclick=" not in js
    assert "payment_provider" not in js  # 前端不展示内部支付通道信息

    # vip.css：表格横向滚动、44px 触控、对比度颜色、移动端与减少动画
    assert ".table-wrap" in css and "overflow-x: auto" in css
    assert "min-height: 44px" in css
    assert ":focus-visible" in css
    assert "#15803d" in css and "#b45309" in css and "#4b5563" in css
    assert "#9ca3af" not in css
    assert "@media (max-width: 640px)" in css
    assert "prefers-reduced-motion" in css

    # widget.js：真实 button、aria-label、safe-area、z-index、暗色/移动端、轻量接口与退避
    assert '<button type="button"' in widget
    assert "aria-label" in widget and "focus-visible" in widget
    assert "safe-area-inset-right" in widget and "top:76px" in widget  # 批N0 右上定位
    assert "z-index:9999" in widget
    assert "prefers-color-scheme: dark" in widget and "prefers-reduced-motion" in widget
    assert "/api/vip/summary" in widget and "/api/vip/me" not in widget
    assert "AbortController" in widget and "visibilitychange" in widget
    assert "setInterval" not in widget
    assert "暂不可用" in widget and "余额不足" in widget


def test_new_routes_registered():
    paths = {getattr(route, "path", "") for route in main.app.routes}
    for path in [
        "/vip/vip.css",
        "/vip/vip.js",
        "/api/vip/summary",
        "/api/pay/resume",
        "/api/admin/orders",
        "/api/admin/orders/{order_no}/refund",
        "/api/admin/reconcile",
        "/api/admin/reconcile/export",
        "/api/admin/audit",
    ]:
        assert path in paths, f"missing route {path}"


def test_static_billing_routes_serve_expected_media_types():
    assert main.vip_portal().media_type == "text/html"
    assert main.vip_css().media_type == "text/css"
    assert main.vip_js().media_type == "application/javascript"
    assert main.vip_widget_js().media_type == "application/javascript"
