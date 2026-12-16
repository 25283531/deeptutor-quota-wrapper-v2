"""LiteLLM 自定义回调插件 (quota_callback.py)"""

import os
import httpx
from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger

BILLING_SERVICE_URL = os.getenv("BILLING_SERVICE_URL", "http://billing-service:8090").rstrip("/")
INTERNAL_API_SECRET = os.getenv("INTERNAL_API_SECRET", "")


def _extract_user_id(data: dict) -> str:
    headers = (
        data.get("proxy_server_request", {}).get("headers")
        or data.get("metadata", {}).get("headers")
        or {}
    )
    lower_headers = {str(k).lower(): str(v) for k, v in headers.items()}
    return (
        lower_headers.get("x-deeptutor-user")
        or data.get("user")
        or data.get("litellm_params", {}).get("metadata", {}).get("requester_user_id")
        or "anonymous"
    )


class DeepTutorQuotaCallback(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        user_id = _extract_user_id(data)
        model = data.get("model", "")

        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{BILLING_SERVICE_URL}/internal/check",
                json={"user_id": user_id, "model": model, "acquire_slot": True},
                headers={"X-Internal-Secret": INTERNAL_API_SECRET},
            )
            if resp.status_code != 200:
                raise HTTPException(status_code=503, detail="Billing service unavailable")
            result = resp.json()
            if not result.get("allowed"):
                raise HTTPException(status_code=402, detail=result.get("reason", "Quota exceeded"))

        data.setdefault("metadata", {})["dt_user_id"] = user_id
        return data

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        litellm_params = kwargs.get("litellm_params", {}) or {}
        metadata = litellm_params.get("metadata", {}) or {}
        user_id = metadata.get("dt_user_id") or _extract_user_id(kwargs)
        model = kwargs.get("model") or getattr(response_obj, "model", "unknown")

        usage = getattr(response_obj, "usage", None)
        if isinstance(usage, dict):
            prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
            completion_tokens = int(usage.get("completion_tokens", 0) or 0)
            total_tokens = int(usage.get("total_tokens", 0) or (prompt_tokens + completion_tokens))
        elif usage is not None:
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
            total_tokens = int(getattr(usage, "total_tokens", 0) or (prompt_tokens + completion_tokens))
        else:
            prompt_tokens = completion_tokens = total_tokens = 0

        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(
                f"{BILLING_SERVICE_URL}/internal/deduct",
                json={
                    "user_id": user_id,
                    "model": model,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                    "request_id": getattr(response_obj, "id", None),
                },
                headers={"X-Internal-Secret": INTERNAL_API_SECRET},
            )

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        litellm_params = kwargs.get("litellm_params", {}) or {}
        metadata = litellm_params.get("metadata", {}) or {}
        user_id = metadata.get("dt_user_id") or _extract_user_id(kwargs)

        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(
                f"{BILLING_SERVICE_URL}/internal/release_slot",
                json={"user_id": user_id},
                headers={"X-Internal-Secret": INTERNAL_API_SECRET},
            )


proxy_handler_instance = DeepTutorQuotaCallback()
