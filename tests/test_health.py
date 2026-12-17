"""健康检查端点测试：/health 仅在 DB 与 Redis 都可用时返回 200。"""

import json

from app import main


def test_health_ok(monkeypatch):
    monkeypatch.setattr(main.quota_engine, "ping", lambda: True)
    resp = main.health()
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body == {"status": "ok", "db": True, "redis": True}


def test_health_redis_down_returns_503(monkeypatch):
    def _boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(main.quota_engine, "ping", _boom)
    resp = main.health()
    assert resp.status_code == 503
    body = json.loads(resp.body)
    assert body["status"] == "error"
    assert body["db"] is True
    assert body["redis"] is False


def test_health_db_down_returns_503(monkeypatch):
    class BrokenEngine:
        def connect(self):
            raise RuntimeError("db down")

    monkeypatch.setattr(main, "engine", BrokenEngine())
    monkeypatch.setattr(main.quota_engine, "ping", lambda: True)
    resp = main.health()
    assert resp.status_code == 503
    body = json.loads(resp.body)
    assert body["db"] is False and body["redis"] is True


def test_health_does_not_leak_secrets(monkeypatch):
    monkeypatch.setattr(main.quota_engine, "ping", lambda: True)
    resp = main.health()
    text = resp.body.decode()
    for needle in ("SECRET", "KEY", "admin", "password", "sk-"):
        assert needle.lower() not in text.lower()
