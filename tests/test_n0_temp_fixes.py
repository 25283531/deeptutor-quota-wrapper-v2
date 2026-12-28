"""批N0：服务器临时修复入仓契约（dt_token/uid/悬浮球/compose/N1 开关）。

真实 IP 信任链为服务器实测项（PREDEPLOY 5.2），本文件只钉住
「不放宽」口径的文档与配置默认值，不宣称实测已通。
"""

import re
import time

import pytest
import yaml

from app import auth_utils as au
from app import config as cfg
from tests.helpers import ROOT, load_sitecustomize, make_jwt, make_request


def _scope(headers=None):
    return {"type": "http",
            "headers": [(k.lower().encode(), v.encode())
                        for k, v in (headers or {}).items()],
            "query_string": b""}


def test_dt_token_cookie_first_both_sides(monkeypatch):
    monkeypatch.setenv("QUOTA_ALLOW_ANONYMOUS", "false")
    monkeypatch.setenv("DEEPTUTOR_JWT_UID_CLAIM", "uid")
    monkeypatch.setattr(cfg, "DEEPTUTOR_JWT_UID_CLAIM", "uid")
    sc = load_sitecustomize()
    assert sc._COOKIE_NAMES[0] == au._COOKIE_NAMES[0] == "dt_token"
    now = int(time.time())
    valid = make_jwt({"uid": "alice", "exp": now + 3600})
    cookie = f"dt_token={valid}"
    assert sc._extract_user_id_from_scope(_scope({"cookie": cookie})) == "alice"
    assert au.resolve_authenticated_user(
        make_request(headers={"cookie": cookie})) == "alice"
    # 伪造 dt_token 不采信
    forged = make_jwt({"uid": "mallory", "exp": now + 3600}, secret="x" * 32)
    assert au.resolve_authenticated_user(
        make_request(headers={"cookie": f"dt_token={forged}"})) is None


def test_uid_claim_default_uid_everywhere():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    for svc in ("deeptutor", "billing-service"):
        env = compose["services"][svc]["environment"]
        assert "DEEPTUTOR_JWT_UID_CLAIM=${DEEPTUTOR_JWT_UID_CLAIM:-uid}" in env
    env_raw = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert re.search(r"^DEEPTUTOR_JWT_UID_CLAIM=uid$", env_raw, re.MULTILINE)
    for path in ("billing-service/app/config.py", "deeptutor-overlay/sitecustomize.py"):
        src = (ROOT / path).read_text(encoding="utf-8")
        assert 'os.getenv("DEEPTUTOR_JWT_UID_CLAIM", "uid")' in src, path


def test_compose_no_comment_env_item_and_registration_default_off():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    for svc, spec in compose["services"].items():
        for item in spec.get("environment") or []:
            assert isinstance(item, str) and item.strip(), (svc, item)
    env = compose["services"]["billing-service"]["environment"]
    assert "REGISTRATION_ENABLED=${REGISTRATION_ENABLED:-false}" in env
    assert cfg.REGISTRATION_ENABLED is False


def test_registration_enabled_true_rejected_until_n1(monkeypatch):
    monkeypatch.setattr(cfg, "REGISTRATION_ENABLED", True)
    with pytest.raises(RuntimeError, match="REGISTRATION_ENABLED"):
        cfg.validate_runtime_config()


def test_widget_top_right_and_dt_token_key():
    widget = (ROOT / "billing-service/app/static/widget.js").read_text(encoding="utf-8")
    assert "top:76px" in widget and "bottom:max(20px" not in widget
    assert widget.index('"dt_token"') < widget.index('"deeptutor_token"')
    vip = (ROOT / "billing-service/app/static/vip.js").read_text(encoding="utf-8")
    assert vip.index('"dt_token"') < vip.index('"deeptutor_token"')


def test_realip_docs_no_broadening():
    predeploy = (ROOT / "docs/PREDEPLOY.md").read_text(encoding="utf-8")
    assert "5.2 真实 IP 信任链核查" in predeploy
    assert "remote_ip=127.0.0.1" in predeploy
    assert "禁止" in predeploy and "/24" in predeploy
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "批N0" in readme and "不宣称已校验 iss/aud" in readme
