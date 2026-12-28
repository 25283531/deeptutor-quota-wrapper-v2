"""Pytest 公共配置：环境变量基线、缺失依赖桩（redis/httpx/litellm）、数据库夹具。"""

import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "billing-service"
for path in (str(ROOT), str(SRC)):
    if path not in sys.path:
        sys.path.insert(0, path)

# 测试环境基线：所有密钥合法（非占位、长度 >= 24），本地 mock 模式且指向 localhost
BASE_ENV = {
    "INTERNAL_API_SECRET": "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",
    "ADMIN_API_KEY": "b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7",
    "DEEPTUTOR_JWT_SECRET": "c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8",
    "LITELLM_MASTER_KEY": "sk-1234567890abcdefghijklmnopqrstuv",
    "UPSTREAM_OPENAI_API_KEY": "sk-upstream1234567890abcdefghijklmn",
    "EPAY_API_URL": "https://pay.realgateway.com/submit.php",
    "EPAY_PID": "1001",
    "EPAY_KEY": "d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9",
    "XUNHU_APPID": "e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0",
    "XUNHU_APPSECRET": "f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1",
    "PAYMENT_PROVIDER": "mock",
    "ALLOW_MOCK_PAYMENTS": "true",
    "PUBLIC_BASE_URL": "http://localhost",
    "DATABASE_URL": "sqlite:///:memory:",
    "DEEPTUTOR_JWT_ALG": "HS256",
    "DEEPTUTOR_JWT_UID_CLAIM": "sub",
    "IDENTITY_TOKEN_TTL": "60",
    "LEASE_TTL_SECONDS": "300",
    "DEDUCT_MAX_RETRIES": "2",
    "DEDUCT_RETRY_BASE_SECONDS": "0.02",
}
os.environ.update(BASE_ENV)

# --- 始终注入轻量 redis 桩，避免测试触发真实网络；租约逻辑测试通过 FakeRedis 覆盖 ---
_redis_stub = types.ModuleType("redis")


class _DummyScript:
    def __call__(self, *args, **kwargs):
        return [1, 1, "OK"]


class _StubRedisClient:
    def register_script(self, script):
        return _DummyScript()

    def get(self, *args, **kwargs):
        return None

    def set(self, *args, **kwargs):
        return True

    def decr(self, *args, **kwargs):
        return 0

    def ping(self) -> bool:
        return True


_redis_stub.Redis = types.SimpleNamespace(from_url=lambda *a, **k: _StubRedisClient())
sys.modules["redis"] = _redis_stub

# --- httpx 桩（调用回调插件测试时按用例替换为 FakeAsyncClient） ---
_httpx_stub = types.ModuleType("httpx")


class _StubAsyncClient:
    pass


_httpx_stub.AsyncClient = _StubAsyncClient
_httpx_stub.Client = _StubAsyncClient
sys.modules["httpx"] = _httpx_stub

# --- litellm 自定义回调基类桩 ---
try:  # pragma: no cover
    import litellm.integrations.custom_logger  # noqa: F401
except Exception:
    _litellm_pkg = types.ModuleType("litellm")
    _litellm_integrations = types.ModuleType("litellm.integrations")
    _custom_logger = types.ModuleType("litellm.integrations.custom_logger")

    class CustomLogger:  # noqa: D401
        pass

    _custom_logger.CustomLogger = CustomLogger
    _litellm_integrations.custom_logger = _custom_logger
    _litellm_pkg.integrations = _litellm_integrations
    sys.modules["litellm"] = _litellm_pkg
    sys.modules["litellm.integrations"] = _litellm_integrations
    sys.modules["litellm.integrations.custom_logger"] = _custom_logger


@pytest.fixture()
def db_env(tmp_path):
    """每个用例独立的 SQLite 文件库，兼容并发线程使用。"""
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker

    from app.database import Base

    db_file = tmp_path / "test_billing.db"
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = Session()
    try:
        yield SimpleNamespace(session=session, Session=Session, engine=engine, path=db_file)
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def lease_engine(monkeypatch):
    """给 app.main 注入基于 FakeRedis 的真实 QuotaEngine（ZSET 租约逻辑）。"""
    from app import main
    from app.quota_engine import (
        LUA_ACQUIRE_LEASE,
        LUA_REFRESH_LEASE,
        LUA_RELEASE_LEASE,
        QuotaEngine,
    )
    from tests.fakes import FakeRedis

    fake = FakeRedis()
    engine = QuotaEngine.__new__(QuotaEngine)
    engine.client = fake
    engine._acquire = fake.register_script(LUA_ACQUIRE_LEASE)
    engine._release = fake.register_script(LUA_RELEASE_LEASE)
    engine._refresh = fake.register_script(LUA_REFRESH_LEASE)
    engine.lease_ttl_ms = 300_000
    monkeypatch.setattr(main, "quota_engine", engine)
    return SimpleNamespace(engine=engine, redis=fake)
