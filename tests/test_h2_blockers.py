"""批H2 有条件通过阻塞修复：受信代理默认收窄、租约续期上限、
nonce 未来时间戳过期。"""

import asyncio
import json
import logging
import time
from pathlib import Path

import pytest

from app import config as cfg
from app import main
from app.rate_limit import client_ip_from_headers
from tests.fakes import FakeAsyncClient, FakeResponse, now_ms
from tests.helpers import internal_headers, load_quota_callback
from tests.test_asgi_payment import _asgi_call

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TRUSTED = "127.0.0.0/8,::1/128"


# ---------- 阻塞1 受信代理默认仅回环 ----------
def test_trusted_proxy_default_loopback_only():
    assert cfg.TRUSTED_PROXY_CIDRS == DEFAULT_TRUSTED
    compose = (ROOT / "docker-compose.yml").read_text()
    assert f"TRUSTED_PROXY_CIDRS=${{TRUSTED_PROXY_CIDRS:-{DEFAULT_TRUSTED}}}" in compose
    for rfc1918 in ("172.16.0.0/12", "10.0.0.0/8", "192.168.0.0/16"):
        assert rfc1918 not in compose.split("TRUSTED_PROXY_CIDRS=")[1].split("\n")[0]
    env_example = (ROOT / ".env.example").read_text()
    assert f"TRUSTED_PROXY_CIDRS={DEFAULT_TRUSTED}" in env_example
    assert "Caddy" in env_example

    xff = {"x-forwarded-for": "203.0.113.5"}
    # 默认配置：RFC1918 来源 XFF 不采信，取直连地址
    for direct in ("172.16.0.5", "10.0.0.5", "192.168.1.5"):
        assert client_ip_from_headers(xff, direct, DEFAULT_TRUSTED) == direct
    # 回环来源采信
    assert client_ip_from_headers(xff, "127.0.0.1", DEFAULT_TRUSTED) == "203.0.113.5"
    assert client_ip_from_headers(xff, "::1", DEFAULT_TRUSTED) == "203.0.113.5"
    # 显式配置 Caddy 网段后采信该网段，网段外仍不采信
    explicit = "127.0.0.0/8,::1/128,172.20.0.0/16"
    assert client_ip_from_headers(xff, "172.20.0.5", explicit) == "203.0.113.5"
    assert client_ip_from_headers(xff, "172.21.0.5", explicit) == "172.21.0.5"
    # 链尾剥离受信代理，伪造链首不生效
    chain = {"x-forwarded-for": "1.2.3.4, 203.0.113.5, 172.20.0.9"}
    assert client_ip_from_headers(chain, "172.20.0.5", explicit) == "203.0.113.5"


# ---------- 阻塞2 租约续期上限（服务端） ----------
def test_lease_refresh_caps_server_side(lease_engine, monkeypatch, caplog):
    engine = lease_engine.engine
    fake = lease_engine.redis
    # 次数上限：2 次成功，第 3 次超限释放
    monkeypatch.setattr(cfg, "LEASE_MAX_REFRESH_COUNT", 2)
    monkeypatch.setattr(cfg, "LEASE_MAX_LIFETIME_SECONDS", 3600)
    assert engine.check("u-cap", 50000, 2, acquire_slot=True, lease_id="LC")[0]
    assert engine.refresh_lease("u-cap", "LC") is True
    assert engine.refresh_lease("u-cap", "LC") is True
    with caplog.at_level(logging.ERROR, logger="billing.quota_engine"):
        assert engine.refresh_lease("u-cap", "LC") is False
    assert "LC" not in fake.zsets["dt:lease:u-cap"]
    assert "cap exceeded" in caplog.text

    # 最大总时长：创建时间已超上限，续期拒绝并释放
    monkeypatch.setattr(cfg, "LEASE_MAX_REFRESH_COUNT", 60)
    assert engine.check("u-cap", 50000, 2, acquire_slot=True, lease_id="LD")[0]
    fake.hashes["dt:lease_meta:u-cap"]["LD"] = f"{now_ms() - 3601_000}:0"
    assert engine.refresh_lease("u-cap", "LD") is False
    assert "LD" not in fake.zsets["dt:lease:u-cap"]

    # 续期到期时刻钳制在创建时间+最大时长内
    monkeypatch.setattr(cfg, "LEASE_MAX_LIFETIME_SECONDS", 400)
    assert engine.check("u-cap", 50000, 2, acquire_slot=True, lease_id="LE")[0]
    created = now_ms() - 200_000
    fake.hashes["dt:lease_meta:u-cap"]["LE"] = f"{created}:0"
    assert engine.refresh_lease("u-cap", "LE") is True
    assert fake.zsets["dt:lease:u-cap"]["LE"] == created + 400_000


def test_lease_refresh_interval_startup_guard(monkeypatch, tmp_path):
    # billing 启动校验：间隔 >= TTL 拒绝
    monkeypatch.setattr(cfg, "LEASE_REFRESH_INTERVAL_SECONDS", cfg.LEASE_TTL_SECONDS)
    with pytest.raises(RuntimeError) as exc:
        cfg.validate_runtime_config()
    assert "LEASE_REFRESH_INTERVAL_SECONDS" in str(exc.value)
    monkeypatch.setattr(cfg, "LEASE_REFRESH_INTERVAL_SECONDS", 0)
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    monkeypatch.setattr(cfg, "LEASE_REFRESH_INTERVAL_SECONDS", 60)
    monkeypatch.setattr(cfg, "LEASE_MAX_LIFETIME_SECONDS", cfg.LEASE_TTL_SECONDS - 1)
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    monkeypatch.setattr(cfg, "LEASE_MAX_LIFETIME_SECONDS", 3600)
    monkeypatch.setattr(cfg, "LEASE_MAX_REFRESH_COUNT", 0)
    with pytest.raises(RuntimeError):
        cfg.validate_runtime_config()
    monkeypatch.setattr(cfg, "LEASE_MAX_REFRESH_COUNT", 60)
    cfg.validate_runtime_config()  # 合法组合不拒绝

    # LiteLLM 侧启动校验：间隔 >= TTL 加载即拒绝
    monkeypatch.setenv("DEDUCT_DEAD_LETTER_PATH", str(tmp_path / "dl.jsonl"))
    monkeypatch.setenv("LEASE_TTL_SECONDS", "300")
    monkeypatch.setenv("LEASE_REFRESH_INTERVAL_SECONDS", "300")
    with pytest.raises(RuntimeError):
        load_quota_callback(monkeypatch, FakeAsyncClient)
    monkeypatch.setenv("LEASE_REFRESH_INTERVAL_SECONDS", "60")
    load_quota_callback(monkeypatch, FakeAsyncClient)


def test_lease_refresh_loop_cap_stops_and_alerts(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("DEDUCT_DEAD_LETTER_PATH", str(tmp_path / "dl.jsonl"))
    monkeypatch.setenv("LEASE_TTL_SECONDS", "300")
    monkeypatch.setenv("LEASE_REFRESH_INTERVAL_SECONDS", "0.01")
    monkeypatch.setenv("LEASE_MAX_REFRESH_COUNT", "2")
    monkeypatch.setenv("LEASE_MAX_LIFETIME_SECONDS", "3600")
    qc = load_quota_callback(monkeypatch, FakeAsyncClient)
    cb = qc.DeepTutorQuotaCallback()
    FakeAsyncClient.reset(scripted=[FakeResponse(200, {"refreshed": True})] * 10)

    async def run():
        cb._start_lease_refresh("alice", "LEASE-CAP")
        await asyncio.sleep(0.15)

    with caplog.at_level(logging.ERROR, logger="litellm.quota_callback"):
        asyncio.run(run())
    calls = [c for c in FakeAsyncClient.calls
             if c["url"].endswith("/internal/refresh_slot")]
    assert len(calls) == 2  # 超最大次数停任务，不再续期
    assert "LEASE-CAP" not in cb._lease_refresh_tasks
    assert "cap exceeded" in caplog.text


# ---------- 阻塞3 nonce 未来时间戳 ----------
def test_nonce_future_timestamp_replay_rejected(db_env, lease_engine, monkeypatch):
    window = max(30, int(cfg.INTERNAL_REPLAY_WINDOW_SECONDS))
    # 单元：未来 ts 的 nonce 在 now+window 后仍未过期（旧实现此处失效）
    main._internal_nonces.clear()
    now = time.time()
    future_ts = now + window - 5
    assert main._nonce_seen("n-future", now, ts=future_ts) is False
    assert main._nonce_seen("n-future", now + window + 1, ts=future_ts) is True
    assert main._nonce_seen("n-future", future_ts + window + 2, ts=future_ts) is False

    # ASGI：未来时间戳首次通过、窗内同 nonce 重放拒绝
    monkeypatch.setattr(main, "SessionLocal", db_env.Session)
    main._internal_nonces.clear()

    def override_get_db():
        yield db_env.session

    main.app.dependency_overrides[main.get_db] = override_get_db
    try:
        payload = {"user_id": "u-future", "acquire_slot": True, "lease_id": "LF1"}
        body = json.dumps(payload, separators=(",", ":")).encode()
        ts = str(int(time.time()) + window - 5)
        nonce = f"nonce-future-{time.time_ns()}"
        sig = main.internal_request_signature(
            main.INTERNAL_API_SECRET, "POST", "/internal/check", body, ts, nonce)
        headers = {
            "content-type": "application/json",
            "x-internal-secret": main.INTERNAL_API_SECRET,
            "x-dt-timestamp": ts,
            "x-dt-nonce": nonce,
            "x-dt-signature": sig,
            **internal_headers("u-future"),
        }
        status, _, resp = asyncio.run(_asgi_call(
            main.app, "POST", "/internal/check", body=body, headers=headers))
        assert status == 200 and json.loads(resp)["allowed"] is True
        status, _, _ = asyncio.run(_asgi_call(
            main.app, "POST", "/internal/check", body=body, headers=headers))
        assert status == 403
    finally:
        main.app.dependency_overrides.pop(main.get_db, None)
        main._internal_nonces.clear()
