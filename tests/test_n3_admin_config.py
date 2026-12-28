"""批N3 管理配置页：只写加密/CSRF/版本冲突/原子回滚/SSRF/倍率新版本。

附补 2 小项：文档降级（热重载未配端点不宣称）、call_type 注入修复。
注册仍挡、真实支付仍关（本批不触碰）。
"""

import json

import pytest
from fastapi import HTTPException

from app import admin_config as acfg
from app import config as cfg
from app import main as main_mod
from app.database import AdminConfigState, AuditLog, PricingVersion
from tests.helpers import ROOT, make_request

MASTER = "m" * 40
SECRET = "sk-provider-secret-abcdef123456"


@pytest.fixture()
def n3_env(db_env, tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_MASTER_KEY", MASTER)
    gen = tmp_path / "litellm" / "config.generated.yaml"
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_LITELLM_PATH", str(gen))
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_RELOAD_URL", "")
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_TEST_ALLOW_HOSTS", set())
    saved = (dict(cfg.MODEL_MULTIPLIERS), dict(cfg.FEATURE_MULTIPLIERS),
             dict(cfg.FEATURE_MIN_TOKENS))
    yield db_env, gen
    cfg.MODEL_MULTIPLIERS.clear(); cfg.MODEL_MULTIPLIERS.update(saved[0])
    cfg.FEATURE_MULTIPLIERS.clear(); cfg.FEATURE_MULTIPLIERS.update(saved[1])
    cfg.FEATURE_MIN_TOKENS.clear(); cfg.FEATURE_MIN_TOKENS.update(saved[2])


def _state(**over):
    state = acfg.default_state()
    state["providers"] = [{
        "name": "deepseek",
        "api_base": "https://api.deepseek.com/v1",
        "models": {"tutor-fast": "deepseek-chat",
                   "tutor-pro": "deepseek-reasoner"},
    }]
    state["active_provider"] = "deepseek"
    state.update(over)
    return state


def _put(db, version, state, keys=None, csrf=True):
    req = main_mod.AdminConfigPutRequest(
        expected_version=version, state=state,
        provider_keys=keys or {})
    token = acfg.issue_csrf_token() if csrf else None
    return main_mod.admin_config_put(
        req, make_request("/api/admin/config", "PUT"),
        x_csrf_token=token, db=db)


def test_crypto_roundtrip_and_tamper(n3_env):
    token = acfg.encrypt_secret(SECRET, aad="deepseek")
    assert SECRET not in token and SECRET[-4:] not in token
    assert acfg.decrypt_secret(token, aad="deepseek") == SECRET
    with pytest.raises(ValueError):
        acfg.decrypt_secret(token, aad="other")  # AAD 绑定供应商
    bad = token[:-2] + ("aa" if not token.endswith("aa") else "bb")
    with pytest.raises(ValueError):
        acfg.decrypt_secret(bad, aad="deepseek")


def test_master_key_missing_fail_closed(db_env, monkeypatch):
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_MASTER_KEY", "")
    with pytest.raises(HTTPException) as exc:
        main_mod.admin_config_get(db=db_env.session)
    assert exc.value.status_code == 503


def test_put_get_write_only_no_tail_and_audit_redacted(n3_env):
    db, gen = n3_env[0].session, n3_env[1]
    out = _put(db, 0, _state(), {"deepseek": SECRET})
    assert out["version"] == 1
    # 未配 reload 端点：如实降级，不宣称热重载
    assert out["reload_status"] == "generated_pending_restart"
    got = main_mod.admin_config_get(db=db)
    blob = json.dumps(got)
    assert SECRET not in blob and SECRET[-4:] not in blob
    assert got["key_status"]["deepseek"]["key_set"] is True
    assert got["reload_configured"] is False
    # DB 只存密文；生成文件含 key 且 0600（LiteLLM 需读，不进仓不回显）
    row = db.get(AdminConfigState, 1)
    assert SECRET not in row.secrets_json
    assert SECRET in gen.read_text()
    assert oct(gen.stat().st_mode)[-3:] == "600"
    assert "tutor-fast" in gen.read_text()
    audits = db.query(AuditLog).all()
    assert audits and all(SECRET not in (a.detail or "")
                          and SECRET[-4:] not in (a.detail or "")
                          for a in audits)


def test_csrf_and_version_conflict(n3_env):
    db = n3_env[0].session
    with pytest.raises(HTTPException) as exc:
        _put(db, 0, _state(), {"deepseek": SECRET}, csrf=False)
    assert exc.value.status_code == 403
    _put(db, 0, _state(), {"deepseek": SECRET})
    with pytest.raises(HTTPException) as exc:
        _put(db, 0, _state())  # 旧 version 重放
    assert exc.value.status_code == 409


def test_multiplier_change_new_pricing_version(n3_env):
    db = n3_env[0].session
    _put(db, 0, _state(), {"deepseek": SECRET})
    before = {r.version for r in db.query(PricingVersion).all()}
    state = _state()
    state["model_multipliers"]["tutor-pro"] = 2.05
    out = _put(db, 1, state)  # key 缺席=保留
    assert cfg.MODEL_MULTIPLIERS["tutor-pro"] == 2.05  # 即时生效
    assert out["pricing_version"] not in before
    snap = json.loads(db.get(PricingVersion,
                             out["pricing_version"]).snapshot_json)
    assert snap["model_multipliers"]["tutor-pro"] == 2.05
    # 敞口超限拒绝
    state["model_multipliers"]["tutor-pro"] = 100
    with pytest.raises(HTTPException) as exc:
        _put(db, 2, state)
    assert exc.value.status_code == 422


def test_reload_failure_rolls_back_file_and_db(n3_env, monkeypatch):
    db, gen = n3_env[0].session, n3_env[1]
    _put(db, 0, _state(), {"deepseek": SECRET})
    old_content = gen.read_text()
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_RELOAD_URL",
                        "http://litellm:4000/reload")
    monkeypatch.setattr(main_mod, "_attempt_litellm_reload",
                        lambda: False)
    state = _state()
    state["providers"][0]["models"]["tutor-fast"] = "other-model"
    with pytest.raises(HTTPException) as exc:
        _put(db, 1, state)
    assert exc.value.status_code == 502
    assert gen.read_text() == old_content  # 原子回滚旧版
    assert db.get(AdminConfigState, 1).version == 1  # 未落库


def test_active_without_key_rejected(n3_env):
    db = n3_env[0].session
    with pytest.raises(HTTPException) as exc:
        _put(db, 0, _state())
    assert exc.value.status_code == 422


def test_ssrf_test_connection(n3_env):
    # 私网解析拒绝（DNS rebinding 目标）
    with pytest.raises(acfg.ConfigError):
        acfg.test_connection(
            "https://evil.example.com/v1", SECRET,
            resolver=lambda h, p: ["127.0.0.1"],
            getter=lambda *a: (200, b"{}"))
    with pytest.raises(acfg.ConfigError):
        acfg.test_connection(
            "https://evil.example.com/v1", SECRET,
            resolver=lambda h, p: ["93.184.216.34", "10.0.0.1"],
            getter=lambda *a: (200, b"{}"))
    # 明文 http 非 allowlist 拒绝
    with pytest.raises(acfg.ConfigError):
        acfg.test_connection(
            "http://api.example.com/v1", SECRET,
            resolver=lambda h, p: ["93.184.216.34"],
            getter=lambda *a: (200, b"{}"))
    # 公网 https 钉 IP 通过，不回显 key
    seen = {}

    def getter(host, ip, port, tls, path, key):
        seen.update(host=host, ip=ip, path=path)
        return 200, b'{"data":[]}'

    out = acfg.test_connection(
        "https://api.example.com/v1", SECRET,
        resolver=lambda h, p: ["93.184.216.34"], getter=getter)
    assert out == {"ok": True, "status_code": 200,
                   "host": "api.example.com"}
    assert seen == {"host": "api.example.com", "ip": "93.184.216.34",
                    "path": "/v1/models"}
    assert SECRET not in json.dumps(out)


def test_call_type_injection_ignored(monkeypatch, tmp_path):
    """补项：请求体 call_type 客户端可控，注入 embedding 不得冒领标签；
    只信 LiteLLM 框架 call_type 参数。"""
    from tests.fakes import FakeAsyncClient
    from tests.helpers import load_quota_callback
    monkeypatch.setenv("DEDUCT_DEAD_LETTER_PATH", str(tmp_path / "dl.jsonl"))
    qc = load_quota_callback(monkeypatch, FakeAsyncClient)
    assert qc._is_embedding_call("embedding")
    assert not qc._is_embedding_call("acompletion",
                                     {"call_type": "embedding"})
    assert not qc._is_embedding_call(None, {"call_type": "embedding"})
    assert not qc._is_embedding_call("", {"call_type": "aembedding"})


def test_docs_downgrade_and_public_403_assets():
    """补项：文档降级口径入仓；Caddy 公网对管理配置页 403 口径。"""
    doc = (ROOT / "docs" / "ADMIN-CONFIG.md").read_text(encoding="utf-8")
    assert "待重启" in doc and "不宣称热重载" in doc
    assert "主密钥" in doc and "备份" in doc and "尾 4" in doc
    assert "18081" in doc and "403" in doc
    caddy = (ROOT / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert "handle /admin/config {" in caddy
    assert "respond 403" in caddy
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "N3 exit criteria" in readme
    assert "call_type" in readme and "注入" in readme
