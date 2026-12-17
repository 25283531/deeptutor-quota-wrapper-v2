"""部署资产回归：overlay .pth 注入、可配置端口与 DATA_ROOT 绑定目录。"""

import yaml

from tests.helpers import ROOT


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
