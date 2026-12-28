"""批2 功能倍率：守卫路径映射回归、签名防伪、倍率/最低消费、快照、观察。"""

import json
import os
import subprocess
import sys

import pytest
from fastapi import HTTPException

from app import config as cfg
from app import main
from app.auth_utils import make_internal_identity, verify_internal_identity_claims
from app.database import TokenLedger
from app.pricing import current_snapshot, ensure_pricing_version
from tests.fakes import FakeAsyncClient
from tests.helpers import ROOT, load_quota_callback, load_sitecustomize, make_request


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
    assert set(cfg.FEATURE_MULTIPLIERS) == {"chat", "solve", "research", "question", "embedding"}  # embedding 批N2 计入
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


def test_callback_verify_identity_claims_failure_tuple_unified(monkeypatch, tmp_path):
    """审核必须改1：所有失败分支统一返回 ("","") 2 元组，调用方解包不崩。"""
    monkeypatch.setenv("DEDUCT_DEAD_LETTER_PATH", str(tmp_path / "dl.jsonl"))
    qc = load_quota_callback(monkeypatch, FakeAsyncClient)
    good = qc._make_identity_token("alice", "research")
    assert qc._verify_identity_claims(good) == ("alice", "research")
    assert qc._verify_identity_claims(qc._make_identity_token("alice")) == ("alice", "")
    bad_sig = good[:-1] + ("0" if good[-1] != "0" else "1")
    failures = [
        "",                       # 空 token
        "garbage",                # 格式不符
        "v2.only.three",          # v2 段数不符
        "v1.a.b.c.d.e",           # v1 段数不符
        bad_sig,                  # 签名不符
        qc._make_identity_token(" ", "chat"),          # uid 空白
        qc._make_identity_token("x" * 129, "chat"),    # uid 过长
        "v2.abc.功能.123.nonce.sig",                    # 非 ASCII 走异常分支
    ]
    # 过期：签发后把模块时钟拨到 TTL 之外（拨钟期间断言，恢复后 token 仍有效）
    import time as _time
    real_time = _time.time
    monkeypatch.setattr(qc.time, "time", lambda: real_time() + qc.IDENTITY_TTL_SECONDS + 60)
    assert qc._verify_identity_claims(good) == ("", "")
    monkeypatch.setattr(qc.time, "time", real_time)
    for token in failures:
        assert qc._verify_identity_claims(token) == ("", ""), token
        uid, feat = qc._extract_identity(
            {"proxy_server_request": {"headers": {"X-DT-Internal-Identity": token}}})
        assert (uid, feat) == ("", "")
    # 无密钥同样统一 2 元组
    monkeypatch.setattr(qc, "INTERNAL_API_SECRET", "")
    assert qc._verify_identity_claims(good) == ("", "")


@pytest.mark.parametrize("raw", [
    '{"research": NaN}', '{"research": Infinity}', '{"research": -Infinity}',
    '{"research": true}', '{"research": false}',
])
def test_feature_multipliers_reject_nonfinite_and_bool(monkeypatch, raw):
    """审核必须改2：倍率拒 NaN/Inf/bool（NaN 比较恒 False 会绕过下限）。"""
    monkeypatch.setenv("FEATURE_MULTIPLIERS_JSON", raw)
    with pytest.raises(RuntimeError):
        cfg._feature_overrides("FEATURE_MULTIPLIERS_JSON",
                               cfg._DEFAULT_FEATURE_MULTIPLIERS, float, 0.0001)


@pytest.mark.parametrize("raw", [
    '{"research": 50.5}', '{"research": 50.0}', '{"research": true}',
    '{"research": -1}', '{"research": "50"}',
])
def test_feature_min_tokens_integer_only(monkeypatch, raw):
    """审核必须改2：min_tokens 只接受非负 JSON 整数，拒 float/bool/负数/字符串。"""
    monkeypatch.setenv("FEATURE_MIN_TOKENS_JSON", raw)
    with pytest.raises(RuntimeError):
        cfg._feature_overrides("FEATURE_MIN_TOKENS_JSON",
                               cfg._DEFAULT_FEATURE_MIN_TOKENS, int, 0)


def test_feature_overrides_valid_values_still_accepted(monkeypatch):
    monkeypatch.setenv("FEATURE_MULTIPLIERS_JSON", '{"research": 1.5, "chat": 2}')
    out = cfg._feature_overrides("FEATURE_MULTIPLIERS_JSON",
                                 cfg._DEFAULT_FEATURE_MULTIPLIERS, float, 0.0001)
    assert out["research"] == 1.5 and out["chat"] == 2.0
    monkeypatch.setenv("FEATURE_MIN_TOKENS_JSON", '{"research": 0, "question": 200}')
    out = cfg._feature_overrides("FEATURE_MIN_TOKENS_JSON",
                                 cfg._DEFAULT_FEATURE_MIN_TOKENS, int, 0)
    assert out["research"] == 0 and out["question"] == 200


@pytest.mark.parametrize("env", [
    {"FEATURE_MULTIPLIERS_JSON": '{"research": NaN}'},
    {"FEATURE_MULTIPLIERS_JSON": '{"research": true}'},
    {"FEATURE_MIN_TOKENS_JSON": '{"research": 50.0}'},
    {"FEATURE_MIN_TOKENS_JSON": '{"research": -1}'},
])
def test_feature_overrides_startup_refuses(env):
    """启动拒绝：import app.config（模块级 _feature_overrides）直接失败。"""
    proc = subprocess.run(
        [sys.executable, "-c", "import app.config"],
        cwd=str(ROOT / "billing-service"),
        env={**os.environ, **env}, capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0
    assert "启动配置校验失败" in proc.stderr
