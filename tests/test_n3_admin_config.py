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
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_ALLOWED_PORTS", {443})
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
    # 必修 6：公网面无条件 403，不按 private_ranges 放行；
    # 18081 管理面单独 Caddyfile 只路由管理路径
    assert "remote_ip private_ranges" not in caddy
    admin_caddy = (ROOT / "caddy" / "Caddyfile.admin").read_text(
        encoding="utf-8")
    assert "handle /admin/config {" in admin_caddy
    assert "reverse_proxy billing-service:8090" in admin_caddy
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "N3 exit criteria" in readme
    assert "call_type" in readme and "注入" in readme


# ---- 小江审核 7 必修专项 ----

def test_host_change_requires_refill(n3_env):
    """必修 1：key 绑 host，api_base 主机变更不重填拒绝沿用。"""
    db, gen = n3_env[0].session, n3_env[1]
    _put(db, 0, _state(), {"deepseek": SECRET})
    old_content = gen.read_text()
    state = _state()
    state["providers"][0]["api_base"] = "https://api.other.example.com/v1"
    with pytest.raises(HTTPException) as exc:
        _put(db, 1, state)  # 不重填：旧 key 不得带到新主机
    assert exc.value.status_code == 422
    assert "重填" in exc.value.detail
    assert db.get(AdminConfigState, 1).version == 1
    assert gen.read_text() == old_content
    # 重填新 key 后可保存，生成文件只含新 key
    out = _put(db, 1, state, {"deepseek": "sk-new-host-key-999999"})
    assert out["version"] == 2
    assert "sk-new-host-key-999999" in gen.read_text()
    assert SECRET not in gen.read_text()
    meta = json.loads(db.get(AdminConfigState, 1).secrets_json)["deepseek"]
    assert meta["host"] == "https://api.other.example.com:443"
    # 测试连接用已存 key 发往异 host 同样拒绝
    req = main_mod.AdminConfigTestRequest(
        api_base="https://api.deepseek.com/v1", api_key="",
        provider_name="deepseek")
    with pytest.raises(HTTPException) as exc:
        main_mod.admin_config_test_connection(
            req, make_request("/api/admin/config/test-connection", "POST"),
            x_csrf_token=acfg.issue_csrf_token(), db=db)
    assert exc.value.status_code == 422


def test_legacy_unbound_and_master_rotation_require_refill(
        n3_env, monkeypatch):
    """必修 1/7：旧格式无 host 绑定、主密钥轮换后均须手工重填。"""
    db = n3_env[0].session
    _put(db, 0, _state(), {"deepseek": SECRET})
    # 模拟旧格式：无 host 字段、AAD 只绑供应商名
    row = db.get(AdminConfigState, 1)
    row.secrets_json = json.dumps({"deepseek": {
        "cipher": acfg.encrypt_secret(SECRET, aad="deepseek"),
        "updated_at": "2026-01-01T00:00:00+00:00"}})
    db.commit()
    got = main_mod.admin_config_get(db=db)
    assert got["key_status"]["deepseek"]["needs_refill"] is True
    with pytest.raises(HTTPException) as exc:
        _put(db, 1, _state())
    assert exc.value.status_code == 422
    _put(db, 1, _state(), {"deepseek": SECRET})  # 手工重填恢复
    assert main_mod.admin_config_get(db=db)["key_status"]["deepseek"][
        "needs_refill"] is False
    # 主密钥轮换：旧密文 MAC 不符，保存须重填，不静默沿用
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_MASTER_KEY", "n" * 40)
    got = main_mod.admin_config_get(db=db)
    assert got["key_status"]["deepseek"]["needs_refill"] is True
    with pytest.raises(HTTPException) as exc:
        _put(db, 2, _state())
    assert exc.value.status_code == 422
    _put(db, 2, _state(), {"deepseek": SECRET})
    assert main_mod.admin_config_get(db=db)["key_status"]["deepseek"][
        "needs_refill"] is False


def test_cas_rowcount(n3_env, monkeypatch):
    """必修 2：CAS 条件 UPDATE 校验 rowcount；冲突回滚文件回 409。"""
    db, gen = n3_env[0].session, n3_env[1]
    _put(db, 0, _state(), {"deepseek": SECRET})
    # helper 直测：过期 version rowcount=0，当前 version 成功
    assert main_mod._cas_update_admin_config(db, 0, "{}", "{}") is False
    db.rollback()
    row = db.get(AdminConfigState, 1)
    assert main_mod._cas_update_admin_config(
        db, 1, row.config_json, row.secrets_json) is True
    db.rollback()
    # 集成：CAS 冲突时生成文件回滚旧版、DB 不落库
    old_content = gen.read_text()
    monkeypatch.setattr(main_mod, "_cas_update_admin_config",
                        lambda *a: False)
    state = _state()
    state["providers"][0]["models"]["tutor-fast"] = "other-model"
    with pytest.raises(HTTPException) as exc:
        _put(db, 1, state)
    assert exc.value.status_code == 409
    assert gen.read_text() == old_content
    assert db.get(AdminConfigState, 1).version == 1


def test_rollback_reload_verification(n3_env, monkeypatch):
    """必修 3：回滚后须校验 reload，校验失败不得宣称已回滚生效。"""
    db, gen = n3_env[0].session, n3_env[1]
    _put(db, 0, _state(), {"deepseek": SECRET})
    old_content = gen.read_text()
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_RELOAD_URL",
                        "http://litellm:4000/reload")
    state = _state()
    state["providers"][0]["models"]["tutor-fast"] = "other-model"
    # 首次 reload 失败、回滚 reload 成功
    results = iter([False, True])
    monkeypatch.setattr(main_mod, "_attempt_litellm_reload",
                        lambda: next(results))
    with pytest.raises(HTTPException) as exc:
        _put(db, 1, state)
    assert exc.value.status_code == 502
    assert "已回滚旧配置并校验" in exc.value.detail
    assert gen.read_text() == old_content
    # 回滚 reload 也失败：明确提示人工核对，审计如实记录
    results = iter([False, False])
    monkeypatch.setattr(main_mod, "_attempt_litellm_reload",
                        lambda: next(results))
    with pytest.raises(HTTPException) as exc:
        _put(db, 1, state)
    assert exc.value.status_code == 502
    assert "回滚 reload 校验失败" in exc.value.detail
    assert gen.read_text() == old_content
    assert db.get(AdminConfigState, 1).version == 1
    audits = [a.detail or "" for a in db.query(AuditLog).all()]
    assert any("failed_rollback_reload_failed" in d for d in audits)
    assert any("failed_rolled_back" in d for d in audits)


def test_clear_key_deletes_plaintext_and_dir_0700(n3_env):
    """必修 4：清空 active key 删除生成明文，目录 0700。"""
    db, gen = n3_env[0].session, n3_env[1]
    _put(db, 0, _state(), {"deepseek": SECRET})
    assert SECRET in gen.read_text()
    assert oct(gen.parent.stat().st_mode)[-3:] == "700"
    out = _put(db, 1, _state(), {"deepseek": ""})
    assert out["reload_status"] == "cleared_pending_restart"
    assert not gen.exists()  # 明文不留残留
    assert oct(gen.parent.stat().st_mode)[-3:] == "700"
    got = main_mod.admin_config_get(db=db)
    assert got["key_status"]["deepseek"]["key_set"] is False
    # 已清空后改倍率可保存（不生成无 key 配置），重填后恢复生成
    state = _state()
    state["model_multipliers"]["tutor-pro"] = 2.05
    _put(db, 2, state)
    assert not gen.exists()
    _put(db, 3, state, {"deepseek": SECRET})
    assert SECRET in gen.read_text()


def test_external_inuse_config_not_overwritten_or_deleted(n3_env):
    """生产保护：无生成标记的在用配置不覆盖、不删除。"""
    db, gen = n3_env[0].session, n3_env[1]
    gen.parent.mkdir(parents=True, exist_ok=True)
    gen.write_text("model_list: []  # hand-maintained in-use config\n")
    with pytest.raises(HTTPException) as exc:
        _put(db, 0, _state(), {"deepseek": SECRET})
    assert exc.value.status_code == 422
    assert "拒绝覆盖" in exc.value.detail
    assert "hand-maintained" in gen.read_text()
    # 清空时无标记文件同样不动，如实回报
    gen.unlink()
    _put(db, 0, _state(), {"deepseek": SECRET})
    gen.write_text("model_list: []  # hand-maintained in-use config\n")
    out = _put(db, 1, _state(), {"deepseek": ""})
    assert out["reload_status"] == "cleared_external_config_left"
    assert "hand-maintained" in gen.read_text()


def test_ssrf_port_allowlist_and_crlf(n3_env, monkeypatch):
    """必修 5：端口白名单 + CRLF/控制字符拒绝。"""
    ok_getter = lambda *a: (200, b"{}")
    public = lambda h, p: ["93.184.216.34"]
    # 非白名单端口拒绝（默认仅 443）
    with pytest.raises(acfg.ConfigError):
        acfg.test_connection("https://api.example.com:8443/v1", SECRET,
                             resolver=public, getter=ok_getter)
    with pytest.raises(acfg.ConfigError):
        acfg.validate_state(_state(providers=[{
            "name": "x", "api_base": "https://api.example.com:8443/v1",
            "models": {"tutor-fast": "m1", "tutor-pro": "m2"}}],
            active_provider="x"))
    # 显式 443 通过；登记白名单后 8443 通过
    out = acfg.test_connection("https://api.example.com:443/v1", SECRET,
                               resolver=public, getter=ok_getter)
    assert out["ok"] is True
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_ALLOWED_PORTS", {443, 8443})
    out = acfg.test_connection("https://api.example.com:8443/v1", SECRET,
                               resolver=public, getter=ok_getter)
    assert out["ok"] is True
    # CRLF/控制字符：api_base、key、路径、落库保存均拒绝
    for bad_base in ("https://api.example.com/v1\r\nX-Inject: 1",
                     "https://api.example.com/v1\n",
                     "https://api.example.com\\@evil.example.com/v1"):
        with pytest.raises(acfg.ConfigError):
            acfg.test_connection(bad_base, SECRET,
                                 resolver=public, getter=ok_getter)
    with pytest.raises(acfg.ConfigError):
        acfg.test_connection("https://api.example.com/v1",
                             SECRET + "\r\nX-Inject: 1",
                             resolver=public, getter=ok_getter)
    with pytest.raises(acfg.ConfigError):
        acfg._pinned_get("api.example.com", "93.184.216.34", 443, True,
                         "/v1/models\r\nX-Inject: 1", SECRET)
    db = n3_env[0].session
    with pytest.raises(HTTPException) as exc:
        _put(db, 0, _state(), {"deepseek": SECRET + "\r\nX-Inject: 1"})
    assert exc.value.status_code == 422


# ---- 小江复审 3 组专项（PUT 全程锁/倍率 commit 后应用/SSRF+重定向） ----

def test_put_serialized_by_lock(n3_env, monkeypatch):
    """复审 1：PUT 全程锁——并发保存串行，后到者读到新 version 回 409，
    文件与 DB 不交错（无锁时两者同读 version=1、文件互相覆盖）。"""
    import threading
    import time as _time
    db, gen = n3_env[0].session, n3_env[1]
    _put(db, 0, _state(), {"deepseek": SECRET})
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_RELOAD_URL",
                        "http://litellm:4000/reload")
    entered = threading.Event()

    def slow_reload():
        entered.set()
        _time.sleep(0.3)
        return True

    monkeypatch.setattr(main_mod, "_attempt_litellm_reload", slow_reload)
    results = {}

    def worker(tag, model):
        session = n3_env[0].Session()
        try:
            state = _state()
            state["providers"][0]["models"]["tutor-fast"] = model
            results[tag] = ("ok", _put(session, 1, state))
        except HTTPException as exc:
            results[tag] = ("err", exc.status_code)
        finally:
            session.close()

    t1 = threading.Thread(target=worker, args=("a", "model-a"))
    t1.start()
    assert entered.wait(5)  # a 已进临界区（生成文件后 reload 中）
    t2 = threading.Thread(target=worker, args=("b", "model-b"))
    t2.start()
    t1.join(10)
    t2.join(10)
    assert results["a"][0] == "ok" and results["a"][1]["version"] == 2
    assert results["b"] == ("err", 409)
    assert "model-a" in gen.read_text()
    assert "model-b" not in gen.read_text()
    db.expire_all()
    assert db.get(AdminConfigState, 1).version == 2
    assert not main_mod._admin_config_put_lock.locked()


def test_multipliers_applied_after_commit(n3_env, monkeypatch):
    """复审 2：倍率 commit 后才应用——生成 pricing_version/审计时
    进程仍是旧倍率；commit 失败倍率不生效、文件回滚、DB 不落库。"""
    db, gen = n3_env[0].session, n3_env[1]
    _put(db, 0, _state(), {"deepseek": SECRET})
    old_mult = cfg.MODEL_MULTIPLIERS["tutor-pro"]
    seen = {}
    orig_ensure = main_mod.ensure_pricing_version

    def spy_ensure(session, *a, **k):
        seen["at_pricing"] = cfg.MODEL_MULTIPLIERS["tutor-pro"]
        return orig_ensure(session, *a, **k)

    monkeypatch.setattr(main_mod, "ensure_pricing_version", spy_ensure)
    state = _state()
    state["model_multipliers"]["tutor-pro"] = 2.05
    out = _put(db, 1, state)
    assert seen["at_pricing"] == old_mult  # commit 前未应用
    assert cfg.MODEL_MULTIPLIERS["tutor-pro"] == 2.05  # commit 后生效
    snap = json.loads(db.get(PricingVersion,
                             out["pricing_version"]).snapshot_json)
    assert snap["model_multipliers"]["tutor-pro"] == 2.05

    # commit 失败：倍率保持 2.05 不被新值污染，文件/DB 回滚
    old_content = gen.read_text()
    state2 = _state()
    state2["model_multipliers"]["tutor-pro"] = 1.95
    state2["providers"][0]["models"]["tutor-fast"] = "other-model"
    real_commit = type(db).commit
    fail = {"on": True}

    def flaky_commit(self):
        if fail["on"]:
            fail["on"] = False
            raise RuntimeError("commit boom")
        return real_commit(self)

    monkeypatch.setattr(type(db), "commit", flaky_commit)
    with pytest.raises(RuntimeError):
        _put(db, 2, state2)
    monkeypatch.setattr(type(db), "commit", real_commit)
    assert cfg.MODEL_MULTIPLIERS["tutor-pro"] == 2.05
    assert gen.read_text() == old_content
    db.expire_all()
    assert db.get(AdminConfigState, 1).version == 2


def test_ssrf_private_and_embedded_ips_rejected(n3_env):
    """复审 3a：私网/保留/转换内嵌私网 IP 一律拒绝，getter 不被调用。"""
    called = []
    getter = lambda *a: called.append(a) or (200, b"{}")
    private_ips = [
        "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1",
        "169.254.169.254",  # 云元数据
        "100.64.0.1",  # CGNAT
        "0.0.0.0", "224.0.0.1", "240.0.0.1", "255.255.255.255",
        "192.0.2.1", "198.51.100.1", "203.0.113.1",  # 文档段
        "::1", "fe80::1", "fd00::1", "ff02::1", "::",
        "::ffff:127.0.0.1", "::ffff:10.0.0.1",  # IPv4-mapped
        "64:ff9b::a00:1", "64:ff9b:1::7f00:1",  # NAT64 内嵌私网
        "2002:0a00:0001::1",  # 6to4 内嵌 10.0.0.1
        "2001:db8::1",
    ]
    for ip in private_ips:
        assert acfg._ip_is_public(ip) is False, ip
        with pytest.raises(acfg.ConfigError):
            acfg.test_connection(
                "https://evil.example.com/v1", SECRET,
                resolver=lambda h, p, ip=ip: [ip], getter=getter)
    assert called == []
    # 公网单播（含 NAT64 内嵌公网）仍放行
    assert acfg._ip_is_public("93.184.216.34") is True
    assert acfg._ip_is_public("64:ff9b::5db8:d822") is True


def test_reload_does_not_follow_redirect(n3_env, monkeypatch):
    """复审 3b：reload 3xx 不跟随（master key 不带往重定向目标，
    含私网目标），直连 2xx 才算成功；凭据/fragment URL 直接拒绝。"""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append((self.path, self.headers.get("Authorization")))
            if self.path == "/redir":
                self.send_response(302)
                self.send_header(
                    "Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()
            elif self.path == "/redir-local":
                self.send_response(307)
                self.send_header("Location", "/target")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(cfg, "LITELLM_MASTER_KEY", "master-test-key")
        for path in ("/redir", "/redir-local"):
            monkeypatch.setattr(cfg, "ADMIN_CONFIG_RELOAD_URL", base + path)
            assert main_mod._attempt_litellm_reload() is False
        assert [h[0] for h in hits] == ["/redir", "/redir-local"]
        monkeypatch.setattr(cfg, "ADMIN_CONFIG_RELOAD_URL", base + "/ok")
        assert main_mod._attempt_litellm_reload() is True
        # 凭据/fragment/控制字符 URL 不发请求直接失败
        for bad in (f"http://user:pass@127.0.0.1:{server.server_port}/ok",
                    base + "/ok#frag", base + "/ok\r\nX-Inject: 1",
                    "ftp://127.0.0.1/ok"):
            monkeypatch.setattr(cfg, "ADMIN_CONFIG_RELOAD_URL", bad)
            assert main_mod._attempt_litellm_reload() is False
        assert [h[0] for h in hits] == ["/redir", "/redir-local", "/ok"]
    finally:
        server.shutdown()
        server.server_close()


def test_save_rejects_private_metadata_hosts(n3_env, monkeypatch):
    """复审 5a：保存时拒私网/元数据/非规范数字 IP 主机，
    allowlist 内网供应商显式登记后才放行。"""
    db, gen = n3_env[0].session, n3_env[1]
    bad_bases = [
        "https://169.254.169.254/v1", "https://10.0.0.1/v1",
        "https://172.16.0.1/v1", "https://192.168.1.1/v1",
        "https://127.0.0.1/v1", "https://[::1]/v1",
        "https://[fd00::1]/v1", "https://[::ffff:127.0.0.1]/v1",
        "https://[64:ff9b::a9fe:a9fe]/v1",  # NAT64 内嵌元数据 IP
        "https://localhost/v1", "https://foo.localhost/v1",
        "https://metadata.google.internal/v1",
        "https://db.internal/v1", "https://nas.local/v1",
        "https://2130706433/v1", "https://0x7f000001/v1",
        "https://0177.0.0.1/v1", "https://127.1/v1",
    ]
    for base in bad_bases:
        state = _state()
        state["providers"][0]["api_base"] = base
        with pytest.raises(HTTPException) as exc:
            _put(db, 0, state, {"deepseek": SECRET})
        assert exc.value.status_code == 422, base
    assert not gen.exists()  # 全部未落库未生成
    assert db.get(AdminConfigState, 1) is None or \
        db.get(AdminConfigState, 1).version == 0
    # 公网 IP 字面量与公网域名正常保存
    state = _state()
    state["providers"][0]["api_base"] = "https://93.184.216.34/v1"
    assert _put(db, 0, state, {"deepseek": SECRET})["version"] == 1
    # allowlist 内网供应商：主机+端口双登记后放行
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_TEST_ALLOW_HOSTS",
                        {"litellm-internal"})
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_ALLOWED_PORTS", {443, 11434})
    state = _state()
    state["providers"][0]["api_base"] = "http://litellm-internal:11434/v1"
    assert acfg.validate_state(state)["providers"][0]["api_base"] == \
        "http://litellm-internal:11434/v1"


def test_reload_host_policy(n3_env, monkeypatch):
    """复审 5b：reload 只准内网端点，公网/元数据主机不发请求。"""
    for host in ("litellm", "litellm2", "localhost", "127.0.0.1",
                 "10.0.0.5", "172.20.0.5", "192.168.1.5", "::1",
                 "fd00::5", "litellm.internal", "host.local"):
        assert main_mod._reload_host_allowed(host) is True, host
    for host in ("api.example.com", "93.184.216.34", "8.8.8.8",
                 "169.254.169.254", "metadata.google.internal",
                 "100.64.0.1", "192.0.2.1", "224.0.0.1", "0.0.0.0",
                 "evil.com", "sub.litellm.example.com",
                 # 单标签纯数字/十六进制非规范 IP（回环/元数据）
                 "2130706433", "2852039166", "017700000001",
                 "0x7f000001", "0xa9fea9fe", "0X7F000001"):
        assert main_mod._reload_host_allowed(host) is False, host
    # 纯数字/十六进制主机 allowlist 登记也不放行
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_TEST_ALLOW_HOSTS",
                        {"2130706433", "0xa9fea9fe"})
    assert main_mod._reload_host_allowed("2130706433") is False
    assert main_mod._reload_host_allowed("0xa9fea9fe") is False
    monkeypatch.setattr(cfg, "ADMIN_CONFIG_TEST_ALLOW_HOSTS", set())
    # 策略拒绝时不构造 opener、不发任何请求（master key 不外带）
    def boom():
        raise AssertionError("opener must not be built")

    monkeypatch.setattr(main_mod, "_no_redirect_opener", boom)
    for url in ("https://api.example.com/reload",
                "http://169.254.169.254/latest/meta-data/",
                "http://metadata.google.internal/computeMetadata/v1/",
                "http://2130706433/reload",
                "http://0xa9fea9fe/latest/meta-data/"):
        monkeypatch.setattr(cfg, "ADMIN_CONFIG_RELOAD_URL", url)
        assert main_mod._attempt_litellm_reload() is False


def test_apply_multipliers_update_only(n3_env):
    """复审 2b：倍率只 update 不 clear，无空窗（额外键不被清掉，
    源码无 clear 调用）。"""
    import inspect
    src = inspect.getsource(acfg.apply_multipliers)
    assert ".clear()" not in src
    cfg.MODEL_MULTIPLIERS["sentinel"] = 9.9
    try:
        state = _state()
        state["model_multipliers"]["tutor-pro"] = 2.05
        acfg.apply_multipliers(state)
        assert cfg.MODEL_MULTIPLIERS["tutor-pro"] == 2.05
        assert cfg.MODEL_MULTIPLIERS["sentinel"] == 9.9
    finally:
        cfg.MODEL_MULTIPLIERS.pop("sentinel", None)
