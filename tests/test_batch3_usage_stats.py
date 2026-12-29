"""批3 用量统计：模型/功能/用户/时间聚合、legacy、筛选、参数校验。"""

import asyncio
import re
from datetime import datetime, timedelta, timezone

import pytest

from app import main
from app.database import TokenLedger
from app.usage_stats import usage_stats
from tests.helpers import ROOT
from tests.test_asgi_payment import _asgi_call

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)  # 周四


def _seed(session):
    rows = [
        # user, model, feature, total, weighted, min_hit, days_ago, entry_type
        ("u1", "tutor-fast", "chat", 100, 100, False, 0, "usage"),
        ("u1", "tutor-pro", "research", 10, 100, True, 1, "usage"),
        ("u2", "tutor-fast", "chat", 200, 200, False, 1, "usage"),
        ("u2", "tutor-fast", None, 50, 50, None, 8, "usage"),      # legacy
        ("u3", "tutor-pro", "question", 5, 50, True, 8, "usage"),
        ("u1", "tutor-fast", "chat", 999, 999, False, 0, "refund_reversal"),
        ("u1", "tutor-fast", "chat", 777, 777, False, 40, "usage"),  # 窗口外
    ]
    for i, (user, model, feat, total, weighted, hit, ago, entry) in enumerate(rows):
        session.add(TokenLedger(
            user_id=user, model=model, feature=feat, total_tokens=total,
            weighted_tokens=weighted, prompt_tokens=total // 2,
            completion_tokens=total - total // 2, min_charge_applied=hit,
            entry_type=entry, request_id=f"r3-{i}",
            created_at=NOW - timedelta(days=ago)))
    session.commit()


def test_usage_stats_four_dimensions(db_env):
    _seed(db_env.session)
    out = usage_stats(db_env.session, days=30, now=NOW)
    # 只计 usage 且窗口内：5 行，weighted=500
    assert out["totals"]["calls"] == 5
    assert out["totals"]["weighted_tokens"] == 500
    assert out["totals"]["distinct_users"] == 3
    by_model = {r["model"]: r for r in out["by_model"]}
    assert by_model["tutor-fast"]["calls"] == 3
    assert by_model["tutor-fast"]["weighted_tokens"] == 350
    assert by_model["tutor-fast"]["weighted_share"] == 0.7
    assert by_model["tutor-pro"]["weighted_share"] == 0.3
    by_feature = {r["feature"]: r for r in out["by_feature"]}
    assert by_feature["legacy"]["calls"] == 1
    assert by_feature["research"]["min_charge_hit_rate"] == 1.0
    assert by_feature["chat"]["avg_weighted_per_call"] == 150.0
    by_user = {r["user_id"]: r for r in out["by_user"]}
    assert by_user["u1"]["weighted_tokens"] == 200
    assert out["by_user"][0]["user_id"] == "u2"  # weighted 降序
    # 与账本对账：各维度 weighted 合计 = totals
    for dim in ("by_model", "by_feature", "by_user", "by_time"):
        assert sum(r["weighted_tokens"] for r in out[dim]) == 500, dim


def test_usage_stats_time_buckets_day_and_week(db_env):
    _seed(db_env.session)
    day = usage_stats(db_env.session, days=30, granularity="day", now=NOW)
    buckets = {r["bucket"]: r for r in day["by_time"]}
    assert buckets["2026-12-25"]["calls"] == 1
    assert buckets["2026-12-24"]["weighted_tokens"] == 300
    assert buckets["2026-12-17"]["weighted_tokens"] == 100
    week = usage_stats(db_env.session, days=30, granularity="week", now=NOW)
    wbuckets = {r["bucket"]: r for r in week["by_time"]}
    # 2026-12-21 周一桶含 24/25 日；2026-12-14 周一桶含 17 日
    assert wbuckets["2026-12-21"]["calls"] == 3
    assert wbuckets["2026-12-14"]["calls"] == 2


def test_usage_stats_filters_and_legacy(db_env):
    _seed(db_env.session)
    out = usage_stats(db_env.session, days=30, feature="legacy", now=NOW)
    assert out["totals"]["calls"] == 1
    assert out["by_feature"][0]["feature"] == "legacy"
    out = usage_stats(db_env.session, days=30, user_id="u1",
                      model="tutor-pro", now=NOW)
    assert out["totals"]["calls"] == 1
    assert out["totals"]["weighted_tokens"] == 100


def test_usage_stats_param_clamp_and_granularity(db_env):
    _seed(db_env.session)
    out = usage_stats(db_env.session, days=9999, top_users=9999, now=NOW)
    assert out["days"] == 90
    assert len(out["by_user"]) == 3
    with pytest.raises(ValueError):
        usage_stats(db_env.session, granularity="hour", now=NOW)


def test_admin_usage_endpoint_and_page(db_env):
    _seed(db_env.session)
    out = main.admin_usage_stats(days=30, granularity="day", top_users=20,
                                 user_id=None, model=None, feature=None,
                                 db=db_env.session)
    # 接口用真实 now，种子在 2026-12-25；只断言结构与口径字段齐备
    assert set(out) >= {"totals", "by_model", "by_feature", "by_user", "by_time"}
    routes = {r.path: r for r in main.app.routes}
    assert "/api/admin/usage_stats" in routes
    assert routes["/api/admin/usage_stats"].dependencies  # verify_admin
    page = main.admin_usage_page()
    assert page.path.name == "admin_usage.html"
    html = (main.STATIC_DIR / "admin_usage.html").read_text(encoding="utf-8")
    # CSP script-src 'self' 无 unsafe-inline：脚本必须外置，内联会被拦截
    assert '<script src="/admin/usage.js" defer></script>' in html
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)
    assert "onclick=" not in html
    js_resp = main.admin_usage_js()
    assert js_resp.path.name == "admin_usage.js"
    js = (main.STATIC_DIR / "admin_usage.js").read_text(encoding="utf-8")
    assert "/api/admin/usage_stats" in js and "X-Admin-Key" in js
    assert "localStorage" not in html + js
    assert "sessionStorage" not in html + js
    routes = {r.path for r in main.app.routes}
    assert "/admin/usage" in routes and "/admin/usage.js" in routes


def test_admin_usage_page_and_script_via_asgi(db_env):
    """ASGI 全链：页面 CSP 不放宽、脚本同源可达、数据接口仍鉴权。"""
    _seed(db_env.session)

    def override_get_db():
        yield db_env.session

    main.app.dependency_overrides[main.get_db] = override_get_db
    try:
        status, headers, body = asyncio.run(
            _asgi_call(main.app, "GET", "/admin/usage"))
        assert status == 200
        assert headers["content-type"].startswith("text/html")
        assert headers["cache-control"] == "no-store"
        csp = headers["content-security-policy"]
        script_src = csp.split("script-src")[1].split(";")[0]
        assert "'self'" in script_src and "'unsafe-inline'" not in script_src
        html = body.decode("utf-8")
        assert '<script src="/admin/usage.js" defer></script>' in html
        assert not re.search(r"<script(?![^>]*\bsrc=)", html)

        status, headers, body = asyncio.run(
            _asgi_call(main.app, "GET", "/admin/usage.js"))
        assert status == 200
        assert "javascript" in headers["content-type"]
        assert headers["cache-control"] == "no-cache"
        assert b"/api/admin/usage_stats" in body
        assert b"X-Admin-Key" in body

        # 数据接口无密钥仍拒绝（页面/脚本公开不等于数据公开）
        status, _, _ = asyncio.run(
            _asgi_call(main.app, "GET", "/api/admin/usage_stats"))
        assert status == 403
    finally:
        main.app.dependency_overrides.pop(main.get_db, None)


def test_caddy_admin_usage_public_unconditional_403():
    """Caddy 资产断言（批N3 必修 6）：公网面管理路径无条件 403，
    不按 private_ranges 放行（隧道后源 IP 可能恒为网桥网关）；
    管理访问只走 18081 管理面 Caddyfile.admin。"""
    caddy = (ROOT / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    for handle in ("handle /api/admin/* {", "handle /admin/usage {",
                   "handle /admin/usage.js {", "handle /admin/config {",
                   "handle /admin/config.js {"):
        assert handle in caddy, handle
        block = caddy.split(handle, 1)[1].split("\n    handle ", 1)[0]
        assert "respond 403" in block
        assert "reverse_proxy" not in block
    assert "remote_ip private_ranges" not in caddy
    # 不用通配吞掉 /admin/usagefoo 等相邻路径
    assert "handle /admin/usage*" not in caddy
    assert "handle /admin/*" not in caddy
    admin = (ROOT / "caddy" / "Caddyfile.admin").read_text(encoding="utf-8")
    for handle in ("handle /api/admin/* {", "handle /admin/usage {",
                   "handle /admin/config {"):
        block = admin.split(handle, 1)[1].split("\n    handle", 1)[0]
        assert "reverse_proxy billing-service:8090" in block
    assert "respond 403" in admin  # 非管理路径一律 403
