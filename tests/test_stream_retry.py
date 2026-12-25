"""P0-4b 流式用量估算、扣费失败重试与死信、回调元数据传递。"""

import asyncio
import json

import pytest
import yaml
from fastapi import HTTPException

from tests.fakes import FakeAsyncClient, FakeResponse
from tests.helpers import ROOT, load_quota_callback


class Obj:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


async def drain_retries(cb):
    idle = 0
    for _ in range(150):
        await asyncio.sleep(0.02)
        tasks = list(cb._retry_tasks)
        if tasks:
            idle = 0
            await asyncio.gather(*tasks, return_exceptions=True)
        else:
            idle += 1
            if idle >= 3:
                break


async def run_event_and_drain(cb, kwargs, response):
    await cb.async_log_success_event(kwargs, response, None, None)
    await drain_retries(cb)


@pytest.fixture()
def cb_env(monkeypatch, tmp_path):
    dead_path = tmp_path / "dead_letter.jsonl"
    monkeypatch.setenv("DEDUCT_MAX_RETRIES", "2")
    monkeypatch.setenv("DEDUCT_RETRY_BASE_SECONDS", "0.02")
    monkeypatch.setenv("DEDUCT_DEAD_LETTER_PATH", str(dead_path))
    FakeAsyncClient.reset()
    return dead_path


def _load_cb(monkeypatch):
    qc = load_quota_callback(monkeypatch, FakeAsyncClient)
    return qc, qc.DeepTutorQuotaCallback()


def test_pre_call_prompt_estimate_and_lease_metadata(cb_env, monkeypatch):
    qc, cb = _load_cb(monkeypatch)
    FakeAsyncClient.reset(
        scripted=[FakeResponse(200, {"allowed": True, "lease_id": "LEASE-1"})]
    )
    data = {
        "model": "tutor-fast",
        "messages": [{"role": "user", "content": "请解释量子力学的基本原理和常见应用"}],
        "proxy_server_request": {
            "headers": {"X-DT-Internal-Identity": qc._make_identity_token("alice")}
        },
    }
    asyncio.run(cb.async_pre_call_hook(None, None, data, "completion"))
    meta = data["metadata"]
    assert meta["dt_user_id"] == "alice"
    assert meta["dt_lease_id"] == "LEASE-1"
    assert len(meta["dt_deduct_id"]) >= 16
    assert int(meta["dt_prompt_est"]) >= 10
    call = FakeAsyncClient.calls[0]
    assert call["url"].endswith("/internal/check")
    assert call["json"]["acquire_slot"] is True and call["json"]["lease_id"]
    assert "X-DT-Internal-Identity" in call["headers"]


def test_pre_call_rejects_missing_identity_and_denied_quota(cb_env, monkeypatch):
    qc, cb = _load_cb(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(cb.async_pre_call_hook(None, None, {"model": "tutor-fast"}, "completion"))
    assert exc.value.status_code == 401

    FakeAsyncClient.reset(scripted=[FakeResponse(200, {"allowed": False, "reason": "额度不足"})])
    data = {
        "model": "tutor-fast",
        "proxy_server_request": {
            "headers": {"X-DT-Internal-Identity": qc._make_identity_token("alice")}
        },
    }
    with pytest.raises(HTTPException) as exc2:
        asyncio.run(cb.async_pre_call_hook(None, None, data, "completion"))
    assert exc2.value.status_code == 402


def test_stream_missing_usage_estimates_instead_of_one_token(cb_env, monkeypatch):
    qc, cb = _load_cb(monkeypatch)
    meta = {
        "dt_user_id": "alice",
        "dt_lease_id": "LEASE-1",
        "dt_deduct_id": "deduct-stable-id",
        "dt_prompt_est": 25,
    }
    qc._sign_metadata(meta)
    long_text = "深度学习推理过程需要逐步分析。" * 40
    response = Obj(
        id=None,
        model="tutor-fast",
        usage=None,
        choices=[Obj(message=Obj(content=long_text))],
    )
    FakeAsyncClient.reset()
    asyncio.run(
        cb.async_log_success_event(
            {"model": "tutor-fast", "litellm_params": {"metadata": dict(meta)}},
            response,
            None,
            None,
        )
    )
    payload = FakeAsyncClient.calls[0]["json"]
    expected_completion = qc._estimate_tokens(long_text)
    assert expected_completion > 50
    assert payload["prompt_tokens"] == 25
    assert payload["completion_tokens"] == expected_completion
    assert payload["total_tokens"] == 25 + expected_completion
    assert payload["total_tokens"] > 100
    assert payload["lease_id"] == "LEASE-1"
    assert payload["request_id"] == "deduct-stable-id"


def test_usage_dict_object_and_original_response_fallbacks(cb_env, monkeypatch):
    qc, cb = _load_cb(monkeypatch)
    meta = {"dt_user_id": "alice", "dt_lease_id": "L", "dt_deduct_id": "did", "dt_prompt_est": 10}
    qc._sign_metadata(meta)

    FakeAsyncClient.reset()
    resp_dict = Obj(
        id="chatcmpl-xyz",
        model="tutor-fast",
        usage={"prompt_tokens": 600, "completion_tokens": 400, "total_tokens": 1000},
        choices=[],
    )
    asyncio.run(
        cb.async_log_success_event(
            {"model": "tutor-fast", "litellm_params": {"metadata": dict(meta)}}, resp_dict, None, None
        )
    )
    p = FakeAsyncClient.calls[0]["json"]
    assert (p["prompt_tokens"], p["completion_tokens"], p["total_tokens"]) == (600, 400, 1000)
    assert p["request_id"] == "chatcmpl-xyz"

    class UsageObj:
        prompt_tokens = 12
        completion_tokens = 34
        total_tokens = 46

    FakeAsyncClient.reset()
    resp_obj = Obj(id="id-2", model="tutor-pro", usage=UsageObj(), choices=[])
    asyncio.run(
        cb.async_log_success_event(
            {"model": "tutor-pro", "litellm_params": {"metadata": dict(meta)}}, resp_obj, None, None
        )
    )
    assert FakeAsyncClient.calls[0]["json"]["total_tokens"] == 46

    FakeAsyncClient.reset()
    resp_none = Obj(id="id-3", model="tutor-fast", usage=None, choices=[])
    kwargs = {
        "model": "tutor-fast",
        "litellm_params": {"metadata": dict(meta)},
        "original_response": Obj(
            usage={"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}
        ),
    }
    asyncio.run(cb.async_log_success_event(kwargs, resp_none, None, None))
    assert FakeAsyncClient.calls[0]["json"]["total_tokens"] == 12


def test_deduct_failure_retries_then_succeeds(cb_env, monkeypatch):
    qc, cb = _load_cb(monkeypatch)
    meta = {"dt_user_id": "alice", "dt_lease_id": "LEASE-1", "dt_deduct_id": "did", "dt_prompt_est": 3}
    qc._sign_metadata(meta)
    response = Obj(id="r-1", model="tutor-fast", usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}, choices=[])
    FakeAsyncClient.reset(
        scripted=[FakeResponse(500, text="boom"), FakeResponse(200, {"ok": True})]
    )
    asyncio.run(
        run_event_and_drain(
            cb,
            {"model": "tutor-fast", "litellm_params": {"metadata": dict(meta)}},
            response,
        )
    )
    deduct_calls = [c for c in FakeAsyncClient.calls if c["url"].endswith("/internal/deduct")]
    assert len(deduct_calls) == 2
    assert deduct_calls[0]["json"]["request_id"] == deduct_calls[1]["json"]["request_id"] == "r-1"
    assert deduct_calls[1]["json"]["lease_id"] == "LEASE-1"
    assert not cb_env.exists()


def test_deduct_retry_exhaustion_writes_dead_letter(cb_env, monkeypatch):
    qc, cb = _load_cb(monkeypatch)
    meta = {"dt_user_id": "alice", "dt_lease_id": "LEASE-1", "dt_deduct_id": "did", "dt_prompt_est": 3}
    qc._sign_metadata(meta)
    response = Obj(id="r-1", model="tutor-fast", usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}, choices=[])
    FakeAsyncClient.reset(scripted=[FakeResponse(503, text="down")] * 6)
    asyncio.run(
        run_event_and_drain(
            cb,
            {"model": "tutor-fast", "litellm_params": {"metadata": dict(meta)}},
            response,
        )
    )
    deduct_calls = [c for c in FakeAsyncClient.calls if c["url"].endswith("/internal/deduct")]
    assert len(deduct_calls) == 3  # 初始 + 最多 2 次重试

    lines = cb_env.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["user_id"] == "alice"
    assert record["payload"]["request_id"] == "r-1"
    assert record["payload"]["lease_id"] == "LEASE-1"
    assert "503" in record["error"]


def test_deduct_network_exception_retried(cb_env, monkeypatch):
    qc, cb = _load_cb(monkeypatch)
    meta = {"dt_user_id": "alice", "dt_lease_id": "L", "dt_deduct_id": "did", "dt_prompt_est": 3}
    qc._sign_metadata(meta)
    response = Obj(id="r-exc", model="tutor-fast", usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}, choices=[])
    FakeAsyncClient.reset(scripted=[RuntimeError("network down"), FakeResponse(200, {"ok": True})])
    asyncio.run(
        run_event_and_drain(
            cb,
            {"model": "tutor-fast", "litellm_params": {"metadata": dict(meta)}},
            response,
        )
    )
    assert len(FakeAsyncClient.calls) == 2


def test_missing_identity_skips_deduct(cb_env, monkeypatch):
    qc, cb = _load_cb(monkeypatch)
    FakeAsyncClient.reset()
    asyncio.run(cb.async_log_success_event({"model": "tutor-fast"}, Obj(id="x", usage=None, choices=[]), None, None))
    assert FakeAsyncClient.calls == []


def test_failure_event_releases_lease_id(cb_env, monkeypatch):
    qc, cb = _load_cb(monkeypatch)
    meta = {"dt_user_id": "alice", "dt_lease_id": "LEASE-FAIL"}
    qc._sign_metadata(meta)
    FakeAsyncClient.reset()
    asyncio.run(
        cb.async_log_failure_event({"litellm_params": {"metadata": dict(meta)}}, None, None, None)
    )
    call = FakeAsyncClient.calls[0]
    assert call["url"].endswith("/internal/release_slot")
    assert call["json"] == {"user_id": "alice", "lease_id": "LEASE-FAIL"}
    assert "X-DT-Internal-Identity" in call["headers"]


def test_litellm_and_compose_config_for_stream_and_retry():
    cfg = yaml.safe_load((ROOT / "litellm" / "config.yaml").read_text(encoding="utf-8"))
    opts = [m["litellm_params"].get("stream_options", {}).get("include_usage") for m in cfg["model_list"]]
    assert opts == [True, True]
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "DEDUCT_MAX_RETRIES" in compose and "DEDUCT_DEAD_LETTER_PATH" in compose
    env_raw = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "DEDUCT_MAX_RETRIES" in env_raw
