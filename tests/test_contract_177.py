"""批0 升级契约：DeepTutor 1.7.7 镜像锁定与 wrapper 依赖的上游契约面。

只钉住 wrapper 已依赖的契约（身份提取、守卫路径、注入、模型别名、digest
一致性），不引入行为变更。升级上游版本时本文件应先红、再逐项确认。
"""

import re
import time

import yaml

from app import auth_utils as au
from app import config as cfg
from tests.helpers import ROOT, load_sitecustomize, make_jwt, make_request

EXPECTED_TAG = "1.7.7@sha256:288c5a731cfbeed951a5676101372ef076db789cd1858e1ced6e9b84086af594"
EXPECTED_GUARD_PREFIXES = (
    "/api/chat",
    "/api/v1/chat",
    "/api/solve",
    "/api/research",
    "/api/question",
    "/ws",
    "/api/ws",
)


def _scope(headers=None, query=b"", scope_type="http"):
    return {
        "type": scope_type,
        "headers": [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in (headers or {}).items()
        ],
        "query_string": query,
    }


def test_image_digest_consistent_across_compose_dockerfile_env():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    compose_tag = compose["services"]["deeptutor"]["build"]["args"]["DEEPTUTOR_IMAGE_TAG"]
    assert EXPECTED_TAG in compose_tag

    dockerfile = (ROOT / "deeptutor-overlay" / "Dockerfile").read_text(encoding="utf-8")
    m = re.search(r"ARG DEEPTUTOR_IMAGE_TAG=(\S+)", dockerfile)
    assert m and m.group(1) == EXPECTED_TAG

    env_raw = (ROOT / ".env.example").read_text(encoding="utf-8")
    m = re.search(r"^DEEPTUTOR_IMAGE_TAG=(\S+)", env_raw, re.MULTILINE)
    assert m and m.group(1) == EXPECTED_TAG


def test_canonical_uid_single_claim(monkeypatch):
    # 批H2：canonical uid 收敛单 claim（默认 sub），其他 claim 不再兜底，
    # overlay 与 billing 两侧必须一致，否则同一用户拆成两个计费主体。
    from app import auth_utils as au
    from app import config as cfg

    monkeypatch.setattr(cfg, "DEEPTUTOR_JWT_UID_CLAIM", "sub")
    sc = load_sitecustomize()
    full = {"sub": "s", "user_id": "u", "uid": "i", "id": "d",
            "username": "n", "email": "e"}
    assert sc._pick_uid(full) == au._pick_uid(full) == "s"
    for payload in ({k: v for k, v in full.items() if k != "sub"}, {}):
        assert sc._pick_uid(payload) == au._pick_uid(payload) == ""
    assert sc._pick_uid({"sub": 42}) == au._pick_uid({"sub": 42}) == "42"
    assert sc._pick_uid({"sub": " alice "}) == au._pick_uid({"sub": " alice "}) == "alice"
    assert sc._pick_uid({"sub": True}) == au._pick_uid({"sub": True}) == ""
    assert sc._pick_uid({"sub": {"id": 1}}) == au._pick_uid({"sub": {"id": 1}}) == ""


def test_expired_jwt_rejected_both_sides(monkeypatch):
    monkeypatch.setenv("QUOTA_ALLOW_ANONYMOUS", "false")
    sc = load_sitecustomize()
    now = int(time.time())
    expired = make_jwt({"sub": "alice", "exp": now - 3600})
    valid = make_jwt({"sub": "alice", "exp": now + 3600})

    assert au.verify_jwt(expired) is None
    assert au.verify_jwt(valid)["sub"] == "alice"
    assert sc._uid_from_jwt(expired) == ""
    assert sc._uid_from_jwt(valid) == "alice"
    assert sc._extract_user_id_from_scope(
        _scope({"authorization": f"Bearer {expired}"})
    ) == ""


def test_pb_auth_cookie_contract(monkeypatch):
    monkeypatch.setenv("QUOTA_ALLOW_ANONYMOUS", "false")
    sc = load_sitecustomize()
    now = int(time.time())
    valid = make_jwt({"sub": "alice", "exp": now + 3600})
    # PocketBase pb_auth：JSON 包裹 {"token": ..., "model": {...}}，
    # uid 只取验签 token 的 sub，不信 model.id 自报。
    cookie = 'pb_auth={"token":"' + valid + '","model":{"id":"bob"}}'
    assert sc._extract_user_id_from_scope(_scope({"cookie": cookie})) == "alice"
    assert au.resolve_authenticated_user(make_request(headers={"cookie": cookie})) == "alice"
    assert "pb_auth" in sc._COOKIE_NAMES and "pb_auth" in au._COOKIE_NAMES


def test_guard_path_prefixes_exact_set(monkeypatch):
    monkeypatch.delenv("QUOTA_GUARD_PATHS", raising=False)
    sc = load_sitecustomize()
    assert sc.GUARD_PATH_PREFIXES == EXPECTED_GUARD_PREFIXES


def test_ws_token_only_on_websocket(monkeypatch):
    monkeypatch.setenv("QUOTA_ALLOW_ANONYMOUS", "false")
    sc = load_sitecustomize()
    now = int(time.time())
    valid = make_jwt({"sub": "alice", "exp": now + 3600})
    query = ("token=" + valid).encode()
    assert sc._extract_user_id_from_scope(_scope(query=query, scope_type="websocket")) == "alice"
    assert sc._extract_user_id_from_scope(_scope(query=query, scope_type="http")) == ""
    expired = make_jwt({"sub": "alice", "exp": now - 3600})
    assert sc._extract_user_id_from_scope(
        _scope(query=("token=" + expired).encode(), scope_type="websocket")
    ) == ""


def test_widget_injection_contract():
    nginx = (ROOT / "frontend-injector" / "nginx.conf").read_text(encoding="utf-8")
    assert "sub_filter_types text/html;" in nginx
    assert "sub_filter_once on;" in nginx
    assert """sub_filter '</body>' '<script src="/vip/widget.js" defer></script></body>';""" in nginx
    # 关闭上游压缩是 sub_filter 稳定注入的前提
    assert 'proxy_set_header Accept-Encoding "";' in nginx


def test_model_aliases_match_litellm_config():
    litellm_cfg = yaml.safe_load((ROOT / "litellm" / "config.yaml").read_text(encoding="utf-8"))
    configured = {m["model_name"] for m in litellm_cfg["model_list"]}
    assert configured == set(cfg.MODEL_MULTIPLIERS.keys())
    for tier, policy in cfg.TIER_POLICIES.items():
        assert set(policy.allowed_models) <= configured, f"{tier} references missing model"
