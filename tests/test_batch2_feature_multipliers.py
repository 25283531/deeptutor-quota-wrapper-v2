"""批2 功能倍率：守卫路径映射回归、签名防伪、倍率/最低消费、快照、观察。"""

import json

import pytest
from fastapi import HTTPException

from app import config as cfg
from app import main
from app.auth_utils import make_internal_identity, verify_internal_identity_claims
from app.database import TokenLedger
from app.pricing import current_snapshot, ensure_pricing_version
from tests.helpers import load_sitecustomize, make_request


def _req(uid, feature=""):
    return make_request(path="/internal/deduct", method="POST",
                        headers={"x-dt-internal-identity":
                                 make_internal_identity(uid, feature)})


def test_guard_path_feature_mapping_regression(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_SECRET", "x" * 32)
    sc = load_sitecustomize()
    expected = {
        "/api/chat": "chat", "/api/chat/stream": "chat",
        "/api/v1/chat": "chat", "/api/solve": "solve",
        "/api/solve/step": "solve", "/api/research": "research",
        "/api/research/deep": "research", "/api/question": "question",
        "/ws": "chat", "/api/ws": "chat",
    }
    for path, feat in expected.items():
        assert sc.feature_for_path(path) == feat, path
    # 守卫前缀全覆盖映射（原版改路由/新增守卫先在此暴露）
    for prefix in sc.GUARD_PATH_PREFIXES:
        assert sc.feature_for_path(prefix) != "unknown", prefix
    assert sc.feature_for_path("/api/unknown-thing") == "unknown"
    assert set(cfg.FEATURE_MULTIPLIERS) == {"chat", "solve", "research", "question"}
    assert all(v == 1.0 for v in cfg.FEATURE_MULTIPLIERS.values())  # 起始全 1.0
    assert cfg.FEATURE_MIN_TOKENS["research"] == 100
    assert cfg.FEATURE_MIN_TOKENS["question"] == 50


def test_signed_feature_token_tamper_rejected():
    token = make_internal_identity("alice", "research")
    assert verify_internal_identity_claims(token) == ("alice", "research")
    forged = token.replace(".research.", ".chat.")
    assert verify_internal_identity_claims(forged) == (None, "")
    assert verify_internal_identity_claims(make_internal_identity("alice")) == ("alice", "")


def test_calc_charge_multiplier_and_minimum(monkeypatch):
    assert cfg.calc_charge("tutor-fast", 10, "research") == (100, "research", 1.0, True)
    assert cfg.calc_charge("tutor-fast", 10, "question") == (50, "question", 1.0, True)
    assert cfg.calc_charge("tutor-pro", 1000, "chat") == (2000, "chat", 1.0, False)
    assert cfg.calc_charge("tutor-fast", 10, None)[1] == "chat"  # 缺失登记 chat
    with pytest.raises(ValueError):
        cfg.calc_charge("tutor-fast", 10, "unknown")
    monkeypatch.setitem(cfg.FEATURE_MULTIPLIERS, "research", 1.5)
    assert cfg.calc_charge("tutor-pro", 1000, "research") == (3000, "research", 1.5, False)


def test_deduct_records_feature_snapshot_and_min_hit(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u-feat")
    out = main.internal_deduct(
        main.DeductRequest(user_id="u-feat", model="tutor-fast", total_tokens=10,
                           request_id="r-feat-1", feature="research"),
        _req("u-feat", "research"), session)
    assert out["weighted_deducted"] == 100 and out["min_charge_applied"] is True
    row = session.query(TokenLedger).filter_by(request_id="r-feat-1").one()
    assert (row.feature, row.feature_multiplier, row.min_charge_applied) == ("research", 1.0, True)
    assert row.pricing_version and row.multiplier == 1.0


def test_deduct_unknown_or_mismatched_feature_fail_closed(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u-feat2")
    with pytest.raises(HTTPException) as exc:
        main.internal_deduct(
            main.DeductRequest(user_id="u-feat2", model="tutor-fast",
                               total_tokens=10, feature="unknown"),
            _req("u-feat2", "unknown"), session)
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException):  # body 与签名不一致（防伪）
        main.internal_deduct(
            main.DeductRequest(user_id="u-feat2", model="tutor-fast",
                               total_tokens=10, feature="chat"),
            _req("u-feat2", "research"), session)
    with pytest.raises(HTTPException):  # check 同口径
        main.internal_check(
            main.CheckRequest(user_id="u-feat2", feature="unknown"),
            _req("u-feat2", "unknown"), session)


def test_pricing_snapshot_includes_feature_and_version_bumps(db_env, monkeypatch):
    session = db_env.session
    snap = current_snapshot()
    assert snap["feature_multipliers"]["research"] == 1.0
    assert snap["feature_min_tokens"]["research"] == 100
    v1 = ensure_pricing_version(session)
    session.commit()
    monkeypatch.setitem(cfg.FEATURE_MULTIPLIERS, "research", 2.0)
    v2 = ensure_pricing_version(session)
    session.commit()
    assert v2.version != v1.version
    assert json.loads(v1.snapshot_json)["feature_multipliers"]["research"] == 1.0
    assert json.loads(v2.snapshot_json)["feature_multipliers"]["research"] == 2.0


def test_feature_usage_observation(db_env):
    session = db_env.session
    main.get_or_create_user(session, "u-obs")
    for i, feat in enumerate(["research", "research", "chat"]):
        main.internal_deduct(
            main.DeductRequest(user_id="u-obs", model="tutor-fast",
                               total_tokens=10, request_id=f"r-obs-{i}", feature=feat),
            _req("u-obs", feat), session)
    out = main.admin_feature_usage(days=7, db=session)
    assert out["by_feature"]["research"]["calls"] == 2
    assert out["by_feature"]["research"]["min_charge_hit_rate"] == 1.0
    assert out["by_feature"]["chat"]["weighted_tokens"] == 10
