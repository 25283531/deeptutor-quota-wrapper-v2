"""P1-7 商业模型、会员状态机与权益/文案回归。"""

from datetime import datetime, timedelta, timezone

import pytest
import yaml
from fastapi import HTTPException
from pydantic import ValidationError

from app import config as cfg
from app import main
from app.database import PaymentOrder, UserQuota
from app.membership import (
    apply_tier_entitlement,
    describe_tier_status,
    ensure_utc,
    normalize_tier,
    tier_rank,
)
from tests.helpers import ROOT, internal_headers, jwt_headers, make_request

NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)


# -------------------- 商业目录与定价 --------------------

def test_sku_pricing_no_inversion():
    pro = cfg.PRODUCT_SKUS["pro_monthly"]
    maxi = cfg.PRODUCT_SKUS["max_monthly"]
    pack = cfg.PRODUCT_SKUS["pack_500k"]

    assert (pro.price_fen, pro.grant_tokens, pro.upgrade_tier, pro.tier_days) == (
        1990, 1_200_000, "pro", 30
    )
    assert (maxi.price_fen, maxi.grant_tokens, maxi.upgrade_tier, maxi.tier_days) == (
        9900, 8_000_000, "max", 30
    )
    assert (pack.price_fen, pack.grant_tokens, pack.upgrade_tier, pack.tier_days) == (
        990, 500_000, None, 0
    )

    # 月卡每百万 Token 单价 <= 加油包单价
    assert cfg.price_per_million_yuan(pro) <= cfg.price_per_million_yuan(pack)
    assert cfg.price_per_million_yuan(maxi) <= cfg.price_per_million_yuan(pack)
    # 高等级月卡单价 <= 低等级月卡单价
    assert cfg.price_per_million_yuan(maxi) <= cfg.price_per_million_yuan(pro)
    assert f"{cfg.price_per_million_yuan(pro):.2f}" == "16.58"
    assert f"{cfg.price_per_million_yuan(maxi):.2f}" == "12.38"
    assert f"{cfg.price_per_million_yuan(pack):.2f}" == "19.80"


def test_sku_copy_matches_deliverable_models():
    pro = cfg.PRODUCT_SKUS["pro_monthly"]
    maxi = cfg.PRODUCT_SKUS["max_monthly"]
    pack = cfg.PRODUCT_SKUS["pack_500k"]
    assert "tutor-pro" in pro.description and "120 万" in pro.description
    assert "tutor-fast" in maxi.description and "tutor-pro" in maxi.description
    assert "全量" not in maxi.description
    assert "永久有效" in pack.description


def test_tier_entitlements_only_deliverable_models():
    assert cfg.TIER_POLICIES["free"].allowed_models == ["tutor-fast"]
    assert cfg.TIER_POLICIES["pro"].allowed_models == ["tutor-fast", "tutor-pro"]
    assert cfg.TIER_POLICIES["max"].allowed_models == ["tutor-fast", "tutor-pro"]
    for tier, policy in cfg.TIER_POLICIES.items():
        assert "*" not in policy.allowed_models, f"{tier} still uses wildcard"
        for model in policy.allowed_models:
            assert model in cfg.MODEL_MULTIPLIERS
    assert cfg.is_model_allowed("free", "tutor-fast") is True
    assert cfg.is_model_allowed("free", "tutor-pro") is False
    assert cfg.is_model_allowed("pro", "tutor-pro") is True
    assert cfg.is_model_allowed("max", "gpt-4o") is False
    assert cfg.is_model_allowed("pro", "deepseek-chat") is False


def test_litellm_config_models_match_catalog():
    cfg_yaml = yaml.safe_load((ROOT / "litellm" / "config.yaml").read_text(encoding="utf-8"))
    configured = {m["model_name"] for m in cfg_yaml["model_list"]}
    assert configured == set(cfg.MODEL_MULTIPLIERS.keys()) == {"tutor-fast", "tutor-pro"}
    for tier, policy in cfg.TIER_POLICIES.items():
        assert set(policy.allowed_models) <= configured, f"{tier} references missing model"


def test_calc_weighted_tokens_unknown_model_fails_closed():
    assert cfg.calc_weighted_tokens("tutor-fast", 1000) == 1000
    assert cfg.calc_weighted_tokens("tutor-pro", 1000) == 2000
    with pytest.raises(ValueError):
        cfg.calc_weighted_tokens("gpt-4o", 1000)
    with pytest.raises(ValueError):
        cfg.calc_weighted_tokens("unknown-model", 100)


def test_validate_catalog_detects_inversion(monkeypatch):
    bad = cfg.ProductSKU(
        sku_id="bad_pro",
        title="bad",
        description="bad",
        price_fen=9990,
        grant_tokens=1_000_000,
        upgrade_tier="pro",
        tier_days=30,
    )
    monkeypatch.setitem(cfg.PRODUCT_SKUS, "bad_pro", bad)
    errors = cfg.validate_catalog()
    assert any("定价倒挂" in e for e in errors)


def test_validate_catalog_detects_wildcard_models(monkeypatch):
    pol = cfg.TierPolicy(
        name="max",
        display_name="Max",
        rank=2,
        signup_bonus_tokens=0,
        max_concurrency=15,
        allowed_models=["*"],
    )
    monkeypatch.setitem(cfg.TIER_POLICIES, "max", pol)
    errors = cfg.validate_catalog()
    assert any("通配模型" in e for e in errors)


# -------------------- 会员状态机纯函数 --------------------

def test_tier_rank_and_normalize():
    assert tier_rank("free") < tier_rank("pro") < tier_rank("max")
    assert tier_rank("unknown") == -1

    future = NOW + timedelta(days=5)
    past = NOW - timedelta(days=1)
    assert normalize_tier("pro", future, NOW) == ("pro", future)
    assert normalize_tier("pro", past, NOW) == ("free", None)
    assert normalize_tier("max", None, NOW) == ("free", None)
    assert normalize_tier("free", future, NOW) == ("free", None)
    assert normalize_tier("ghost", future, NOW) == ("free", None)
    assert normalize_tier("pro", future.replace(tzinfo=None), NOW) == ("pro", future)
    assert describe_tier_status("pro", future, NOW) == "active"
    assert describe_tier_status("pro", past, NOW) == "expired"
    assert describe_tier_status("free", None, NOW) == "free"


def test_pack_purchase_does_not_change_tier():
    exp = NOW + timedelta(days=10)
    tier, new_exp = apply_tier_entitlement("pro", exp, cfg.PRODUCT_SKUS["pack_500k"], NOW)
    assert tier == "pro" and ensure_utc(new_exp) == exp


def test_free_buys_pro_starts_now():
    tier, exp = apply_tier_entitlement("free", None, cfg.PRODUCT_SKUS["pro_monthly"], NOW)
    assert tier == "pro" and exp == NOW + timedelta(days=30)


def test_renewal_extends_from_existing_expiry():
    exp = NOW + timedelta(days=10)
    tier, new_exp = apply_tier_entitlement("pro", exp, cfg.PRODUCT_SKUS["pro_monthly"], NOW)
    assert tier == "pro" and new_exp == exp + timedelta(days=30)


def test_upgrade_preserves_remaining_days_and_switches_tier():
    exp = NOW + timedelta(days=10)
    tier, new_exp = apply_tier_entitlement("pro", exp, cfg.PRODUCT_SKUS["max_monthly"], NOW)
    assert tier == "max" and new_exp == exp + timedelta(days=30)


def test_buying_lower_tier_does_not_downgrade_active_higher_tier():
    exp = NOW + timedelta(days=20)
    tier, new_exp = apply_tier_entitlement("max", exp, cfg.PRODUCT_SKUS["pro_monthly"], NOW)
    assert tier == "max" and new_exp == exp


def test_expired_high_tier_buying_pro_becomes_pro():
    past = NOW - timedelta(days=1)
    tier, new_exp = apply_tier_entitlement("max", past, cfg.PRODUCT_SKUS["pro_monthly"], NOW)
    assert tier == "pro" and new_exp == NOW + timedelta(days=30)


def test_max_renewal_extends():
    exp = NOW + timedelta(days=15)
    tier, new_exp = apply_tier_entitlement("max", exp, cfg.PRODUCT_SKUS["max_monthly"], NOW)
    assert tier == "max" and new_exp == exp + timedelta(days=30)


# -------------------- 履约与数据库集成 --------------------

def _add_order(session, order_no, uid, sku_id):
    sku = cfg.PRODUCT_SKUS[sku_id]
    order = PaymentOrder(
        order_no=order_no,
        user_id=uid,
        sku_id=sku_id,
        title=sku.title,
        amount_fen=sku.price_fen,
        provider="mock",
        status="pending",
    )
    session.add(order)
    session.commit()
    return order


def _user(session, uid):
    session.expire_all()
    return session.query(UserQuota).filter_by(user_id=uid).first()


def _set_tier(session, uid, tier, expires_at):
    user = main.get_or_create_user(session, uid)
    user.tier = tier
    user.tier_expires_at = expires_at
    session.commit()
    return user


def test_fulfill_max_user_buying_pro_keeps_max_and_adds_tokens(db_env):
    session = db_env.session
    exp = NOW + timedelta(days=20)
    _set_tier(session, "u-max", "max", exp)
    before_balance = _user(session, "u-max").token_balance

    _add_order(session, "ORD-MAX-PRO", "u-max", "pro_monthly")
    assert main.fulfill_order_idempotent(session, "ORD-MAX-PRO", "T-MAX-PRO") is True

    user = _user(session, "u-max")
    assert user.tier == "max"
    assert ensure_utc(user.tier_expires_at) == exp
    assert user.token_balance == before_balance + cfg.PRODUCT_SKUS["pro_monthly"].grant_tokens


def test_fulfill_pro_renewal_extends_expiry(db_env):
    session = db_env.session
    exp = NOW + timedelta(days=10)
    _set_tier(session, "u-pro", "pro", exp)
    before_balance = _user(session, "u-pro").token_balance

    _add_order(session, "ORD-PRO-RENEW", "u-pro", "pro_monthly")
    assert main.fulfill_order_idempotent(session, "ORD-PRO-RENEW", "T-RENEW") is True

    user = _user(session, "u-pro")
    assert user.tier == "pro"
    delta_days = (ensure_utc(user.tier_expires_at) - exp).total_seconds() / 86400
    assert abs(delta_days - 30) < 0.01
    assert user.token_balance == before_balance + cfg.PRODUCT_SKUS["pro_monthly"].grant_tokens


def test_fulfill_pro_upgrades_to_max_preserving_days(db_env):
    session = db_env.session
    exp = NOW + timedelta(days=10)
    _set_tier(session, "u-up", "pro", exp)

    _add_order(session, "ORD-UP", "u-up", "max_monthly")
    assert main.fulfill_order_idempotent(session, "ORD-UP", "T-UP") is True

    user = _user(session, "u-up")
    assert user.tier == "max"
    delta_days = (ensure_utc(user.tier_expires_at) - exp).total_seconds() / 86400
    assert abs(delta_days - 30) < 0.01


def test_expired_tier_normalized_on_read_and_vip_api(db_env):
    session = db_env.session
    past = datetime.now(timezone.utc) - timedelta(days=1)
    _set_tier(session, "u-exp", "pro", past)

    # get_or_create / internal_check 会归一为 free
    user = main.get_or_create_user(session, "u-exp")
    assert user.tier == "free" and user.tier_expires_at is None

    past2 = datetime.now(timezone.utc) - timedelta(hours=3)
    _set_tier(session, "u-exp2", "max", past2)
    res = main.get_my_quota(make_request(headers=jwt_headers("u-exp2")), db=session)
    assert res["authenticated"] is True
    assert res["tier"] == "free"
    assert res["tier_status"] == "free"
    assert res["tier_expires_at"] is None
    assert res["allowed_models"] == ["tutor-fast"]


def test_vip_me_returns_utc_iso_and_active_status(db_env):
    session = db_env.session
    future = datetime.now(timezone.utc) + timedelta(days=12)
    _set_tier(session, "u-act", "pro", future)
    res = main.get_my_quota(make_request(headers=jwt_headers("u-act")), db=session)
    assert res["tier"] == "pro"
    assert res["tier_status"] == "active"
    assert res["tier_expires_at"].endswith("+00:00")
    assert res["allowed_models"] == ["tutor-fast", "tutor-pro"]
    assert res["max_concurrency"] == 5


def test_internal_check_model_permissions_by_tier(db_env, lease_engine):
    session = db_env.session
    main.get_or_create_user(session, "u-perm")
    req = make_request(method="POST", headers=internal_headers("u-perm"))

    denied = main.internal_check(main.CheckRequest(user_id="u-perm", model="tutor-pro"), req, db=session)
    assert denied["allowed"] is False and "不支持模型 tutor-pro" in denied["reason"]

    # 未知模型（非交付）也拒绝
    unknown = main.internal_check(main.CheckRequest(user_id="u-perm", model="gpt-4o"), req, db=session)
    assert unknown["allowed"] is False

    # 升级 pro 后允许 tutor-pro 且持有相应倍率
    _set_tier(session, "u-perm", "pro", datetime.now(timezone.utc) + timedelta(days=30))
    allowed = main.internal_check(
        main.CheckRequest(user_id="u-perm", model="tutor-pro", acquire_slot=True, lease_id="L-PERM"),
        req,
        db=session,
    )
    assert allowed["allowed"] is True and allowed["tier"] == "pro"


def test_internal_deduct_unknown_model_rejected(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u-badmodel")
    req = make_request(method="POST", headers=internal_headers("u-badmodel"))
    with pytest.raises(HTTPException) as exc:
        main.internal_deduct(
            main.DeductRequest(user_id="u-badmodel", model="gpt-4o", total_tokens=100, request_id="r-x"),
            req,
            db=session,
        )
    assert exc.value.status_code == 400


# -------------------- 管理员接口 --------------------

def _admin_req():
    return make_request(method="POST", path="/api/admin/set_tier")


def test_admin_set_tier_is_idempotent_and_grant_is_explicit(db_env):
    session = db_env.session
    req = main.SetTierRequest(user_id="u-admin", tier="pro", days=30)
    out1 = main.admin_set_tier(req, _admin_req(), db=session)
    assert out1["tier"] == "pro"
    assert out1["granted_tokens"] == 0
    assert out1["token_balance"] == 50_000  # 仅首次注册赠送

    # 重复 set_tier 不再偷偷发月度额度
    out2 = main.admin_set_tier(req, _admin_req(), db=session)
    assert out2["token_balance"] == 50_000

    # 显式 grant_tokens 才增加，且为一次性明确额度
    req2 = main.SetTierRequest(user_id="u-admin", tier="pro", days=30, grant_tokens=1000)
    out3 = main.admin_set_tier(req2, _admin_req(), db=session)
    assert out3["granted_tokens"] == 1000 and out3["token_balance"] == 51_000
    assert out3["tier_expires_at"].endswith("+00:00")

    # 旧字段 grant_monthly_tokens 不再被接受
    with pytest.raises(ValidationError):
        main.SetTierRequest.model_validate(
            {"user_id": "u-admin", "tier": "pro", "grant_monthly_tokens": True}
        )

    # free 清除到期时间
    out4 = main.admin_set_tier(
        main.SetTierRequest(user_id="u-admin", tier="free"), _admin_req(), db=session
    )
    assert out4["tier"] == "free" and out4["tier_expires_at"] is None

    # 付费档 days=0 拒绝、未知档拒绝
    with pytest.raises(HTTPException) as exc:
        main.admin_set_tier(
            main.SetTierRequest(user_id="u-admin", tier="pro", days=0), _admin_req(), db=session
        )
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        main.admin_set_tier(
            main.SetTierRequest(user_id="u-admin", tier="gold"), _admin_req(), db=session
        )
    assert exc.value.status_code == 400


def test_list_skus_exposes_unit_price_and_ordering():
    data = main.list_skus()
    skus = {s["sku_id"]: s for s in data["skus"]}
    assert skus["pro_monthly"]["price_yuan"] == "19.90"
    assert skus["pro_monthly"]["unit_price_per_million_yuan"] == "16.58"
    assert skus["max_monthly"]["unit_price_per_million_yuan"] == "12.38"
    assert skus["pack_500k"]["unit_price_per_million_yuan"] == "19.80"
    assert skus["pack_500k"]["upgrade_tier"] is None
    assert skus["pro_monthly"]["upgrade_tier"] == "pro"
    assert skus["max_monthly"]["upgrade_tier"] == "max"
