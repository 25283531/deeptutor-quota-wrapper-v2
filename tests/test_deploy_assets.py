"""部署资产回归：overlay .pth 注入、可配置端口、DATA_ROOT 绑定目录、健康检查、镜像 digest 锁定与依赖锁定。"""

import re

import yaml

from tests.helpers import ROOT

DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}")


def test_deeptutor_dockerfile_installs_site_packages_pth():
    dockerfile = (ROOT / "deeptutor-overlay" / "Dockerfile").read_text(encoding="utf-8")
    # DeepTutor 1.7.5 supervisor 为 backend 显式设置 PYTHONPATH=/app，
    # 必须通过 site-packages 的 .pth 保证 overlay 的 sitecustomize 仍会加载。
    assert "deeptutor_quota.pth" in dockerfile
    assert "/opt/deeptutor-quota" in dockerfile
    assert "COPY sitecustomize.py /opt/deeptutor-quota/sitecustomize.py" in dockerfile


def test_compose_uses_data_root_bind_mounts_and_configurable_ports():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert "volumes" not in compose
    assert services["caddy"]["ports"] == ["${HTTP_PORT:-80}:80", "${HTTPS_PORT:-443}:443"]
    assert "${DATA_ROOT:-./data}/caddy/data:/data" in services["caddy"]["volumes"]
    assert "${DATA_ROOT:-./data}/caddy/config:/config" in services["caddy"]["volumes"]
    assert "${DATA_ROOT:-./data}/deeptutor:/app/data" in services["deeptutor"]["volumes"]
    assert "${DATA_ROOT:-./data}/billing:/data" in services["billing-service"]["volumes"]
    assert "${DATA_ROOT:-./data}/redis:/data" in services["redis"]["volumes"]


def test_env_example_documents_data_root_and_ports():
    env_raw = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "HTTP_PORT=80" in env_raw
    assert "HTTPS_PORT=443" in env_raw
    assert "DATA_ROOT=./data" in env_raw
    assert "DEEPTUTOR_IMAGE_TAG=1.7.7@sha256:" in env_raw


def _compose():
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


def test_all_services_have_healthcheck_and_depends_on_healthy():
    services = _compose()["services"]
    assert set(services.keys()) == {
        "caddy",
        "frontend-injector",
        "deeptutor",
        "billing-service",
        "litellm",
        "redis",
    }
    for name, svc in services.items():
        hc = svc.get("healthcheck")
        assert isinstance(hc, dict), f"{name} missing healthcheck"
        assert hc.get("test"), f"{name} healthcheck missing test"
        deps = svc.get("depends_on") or {}
        for dep, conf in deps.items():
            assert isinstance(conf, dict) and conf.get("condition") == "service_healthy", (
                f"{name} should wait for {dep} service_healthy"
            )


def test_billing_healthcheck_hits_health_endpoint():
    svc = _compose()["services"]["billing-service"]
    test = svc["healthcheck"]["test"]
    assert any("http://127.0.0.1:8090/health" in str(part) for part in test)
    dockerfile = (ROOT / "billing-service" / "Dockerfile").read_text(encoding="utf-8")
    assert "HEALTHCHECK" in dockerfile and "/health" in dockerfile


def test_images_pinned_by_digest():
    services = _compose()["services"]
    for name in ("caddy", "frontend-injector", "litellm", "redis"):
        image = services[name]["image"]
        assert DIGEST_RE.search(image), f"{name} image not digest-pinned: {image}"

    # deeptutor overlay：compose 默认值与 Dockerfile 默认 ARG 都锁定 digest
    tag = services["deeptutor"]["build"]["args"]["DEEPTUTOR_IMAGE_TAG"]
    assert "1.7.7@sha256:" in tag and DIGEST_RE.search(tag)
    overlay_df = (ROOT / "deeptutor-overlay" / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM ghcr.io/hkuds/deeptutor:${DEEPTUTOR_IMAGE_TAG}" in overlay_df
    assert re.search(r"ARG DEEPTUTOR_IMAGE_TAG=1\.7\.7@sha256:[0-9a-f]{64}", overlay_df)

    # billing-service 基础镜像 digest 锁定
    billing_df = (ROOT / "billing-service" / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"FROM python:3\.12-slim@sha256:[0-9a-f]{64}", billing_df)

    env_raw = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert re.search(r"DEEPTUTOR_IMAGE_TAG=1\.7\.7@sha256:[0-9a-f]{64}", env_raw)


def test_billing_sqlite_single_worker_and_signup_bonus_env():
    svc = _compose()["services"]["billing-service"]
    cmd = " ".join(str(x) for x in svc["command"])
    assert "--workers 1" in cmd
    dockerfile = (ROOT / "billing-service" / "Dockerfile").read_text(encoding="utf-8")
    assert '"--workers", "1"' in dockerfile
    env = "\n".join(str(x) for x in svc["environment"])
    assert "SIGNUP_BONUS_TOKENS=${SIGNUP_BONUS_TOKENS:-50000}" in env
    db_py = (ROOT / "billing-service" / "app" / "database.py").read_text(encoding="utf-8")
    assert "PRAGMA journal_mode=WAL" in db_py
    assert "PRAGMA busy_timeout=30000" in db_py


def test_redis_persistent_and_memory_bounded():
    redis_svc = _compose()["services"]["redis"]
    cmd = " ".join(str(x) for x in redis_svc["command"])
    assert "--appendonly" in cmd and "yes" in cmd
    assert "--maxmemory" in cmd and "--maxmemory-policy" in cmd


def test_dependencies_locked_and_psycopg2_included():
    req = (ROOT / "billing-service" / "requirements.txt").read_text(encoding="utf-8")
    assert all("<" in line for line in req.splitlines() if line.strip() and not line.startswith("#"))
    assert "psycopg2-binary" in req

    lock = (ROOT / "billing-service" / "requirements.lock").read_text(encoding="utf-8")
    for pkg in ("fastapi==", "uvicorn==", "SQLAlchemy==", "redis==", "pydantic==", "httpx==", "psycopg2-binary=="):
        assert pkg in lock, f"requirements.lock missing pin for {pkg}"
    assert "uvloop==" in lock and "httptools==" in lock

    billing_df = (ROOT / "billing-service" / "Dockerfile").read_text(encoding="utf-8")
    assert "requirements.lock" in billing_df
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "billing-service/requirements.lock" in ci


def test_backup_script_and_dockerignore_present():
    backup = ROOT / "scripts" / "backup.sh"
    assert backup.is_file()
    content = backup.read_text(encoding="utf-8")
    assert "src.backup(dst)" in content and "deeptutor-quota-backup-" in content
    assert (ROOT / "billing-service" / ".dockerignore").is_file()
    assert (ROOT / "deeptutor-overlay" / ".dockerignore").is_file()
