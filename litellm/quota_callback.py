"""LiteLLM 自定义回调插件 (quota_callback.py)

身份来源仅接受由 DeepTutor overlay 使用 INTERNAL_API_SECRET 签名的短时身份头
X-DT-Internal-Identity；不再信任客户端自报头、body user 字段或未验签令牌。
"""

import base64
import hashlib
import hmac
import logging
import os
import time
import uuid

import httpx
from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger

logger = logging.getLogger("litellm.quota_callback")

BILLING_SERVICE_URL = os.getenv("BILLING_SERVICE_URL", "http://billing-service:8090").rstrip("/")
INTERNAL_API_SECRET = os.getenv("INTERNAL_API_SECRET", "")
IDENTITY_HEADER = "x-dt-internal-identity"
IDENTITY_TTL_SECONDS = int(os.getenv("IDENTITY_TOKEN_TTL", "60") or "60")


def _b64url_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _make_identity_token(user_id: str) -> str:
    if not INTERNAL_API_SECRET or not user_id:
        return ""
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    uid_b64 = _b64url_encode(user_id.encode("utf-8"))
    msg = f"v1.{uid_b64}.{ts}.{nonce}".encode("ascii")
    sig = hmac.new(INTERNAL_API_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"v1.{uid_b64}.{ts}.{nonce}.{sig}"


def _verify_identity_token(token: str) -> str:
    if not INTERNAL_API_SECRET or not token:
        return ""
    try:
        parts = token.strip().split(".")
        if len(parts) != 5 or parts[0] != "v1":
            return ""
        _, uid_b64, ts_str, nonce, sig = parts
        ts = int(ts_str)
        if abs(time.time() - ts) > max(1, IDENTITY_TTL_SECONDS):
            return ""
        if not nonce or len(nonce) > 64:
            return ""
        msg = f"v1.{uid_b64}.{ts_str}.{nonce}".encode("ascii")
        expected = hmac.new(INTERNAL_API_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return ""
        uid = _b64url_decode(uid_b64).decode("utf-8").strip()
        if not uid or len(uid) > 128:
            return ""
        return uid
    except Exception:
        return ""


def _identity_headers(user_id: str) -> dict:
    headers = {"X-Internal-Secret": INTERNAL_API_SECRET}
    token = _make_identity_token(user_id)
    if token:
        headers["X-DT-Internal-Identity"] = token
    return headers


def _candidate_headers(data: dict) -> dict:
    if not isinstance(data, dict):
        return {}
    proxy = data.get("proxy_server_request") or {}
    headers = proxy.get("headers") if isinstance(proxy, dict) else None
    if not headers:
        meta = data.get("metadata") or {}
        if isinstance(meta, dict):
            headers = meta.get("headers")
    if not headers:
        params = data.get("litellm_params") or {}
        if isinstance(params, dict):
            meta = params.get("metadata") or {}
            if isinstance(meta, dict):
                headers = meta.get("headers")
    return headers if isinstance(headers, dict) else {}


def _extract_user_id(data: dict) -> str:
    headers = _candidate_headers(data)
    token = ""
    for key, value in headers.items():
        if str(key).lower() == IDENTITY_HEADER:
            token = str(value).strip()
            break
    if not token:
        return ""
    return _verify_identity_token(token)


class DeepTutorQuotaCallback(CustomLogger):
    @staticmethod
    def _resolve_event_context(kwargs: dict):
        """返回 (user_id, lease_id)。lease_id 来自 pre_call 写入的 metadata。"""
        params = kwargs.get("litellm_params") or {}
        uid = ""
        lease_id = ""
        if isinstance(params, dict):
            meta = params.get("metadata") or {}
            if isinstance(meta, dict):
                uid = meta.get("dt_user_id") or ""
                lease_id = meta.get("dt_lease_id") or lease_id
        if not uid or not lease_id:
            top_meta = kwargs.get("metadata") or {}
            if isinstance(top_meta, dict):
                if not uid:
                    uid = top_meta.get("dt_user_id") or ""
                if not lease_id:
                    lease_id = top_meta.get("dt_lease_id") or ""
        if not uid:
            uid = _extract_user_id(kwargs)
        return (str(uid).strip() if uid else "", str(lease_id).strip() if lease_id else "")

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        if not INTERNAL_API_SECRET:
            raise HTTPException(status_code=503, detail="Internal identity secret is not configured")
        user_id = _extract_user_id(data)
        if not user_id:
            raise HTTPException(status_code=401, detail="Missing or invalid internal identity")
        model = data.get("model", "")
        lease_id = uuid.uuid4().hex

        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{BILLING_SERVICE_URL}/internal/check",
                json={"user_id": user_id, "model": model, "acquire_slot": True, "lease_id": lease_id},
                headers=_identity_headers(user_id),
            )
            if resp.status_code != 200:
                raise HTTPException(status_code=503, detail="Billing service unavailable")
            result = resp.json()
            if not result.get("allowed"):
                raise HTTPException(status_code=402, detail=result.get("reason", "Quota exceeded"))

        granted_lease = str(result.get("lease_id") or lease_id)
        metadata = data.setdefault("metadata", {})
        metadata["dt_user_id"] = user_id
        metadata["dt_lease_id"] = granted_lease
        return data

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        user_id, lease_id = self._resolve_event_context(kwargs)
        if not user_id:
            logger.warning("LiteLLM success event missing verified user identity; skip deduct")
            return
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

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    f"{BILLING_SERVICE_URL}/internal/deduct",
                    json={
                        "user_id": user_id,
                        "model": model,
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": total_tokens,
                        "request_id": getattr(response_obj, "id", None),
                        "lease_id": lease_id or None,
                    },
                    headers=_identity_headers(user_id),
                )
                if resp.status_code >= 400:
                    logger.error(
                        "billing deduct failed status=%s user=%s body=%s",
                        resp.status_code,
                        user_id,
                        resp.text[:200],
                    )
        except Exception as exc:
            logger.error("billing deduct request failed user=%s error=%s", user_id, exc)

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        user_id, lease_id = self._resolve_event_context(kwargs)
        if not user_id:
            logger.warning("LiteLLM failure event missing verified user identity; skip release")
            return

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(
                    f"{BILLING_SERVICE_URL}/internal/release_slot",
                    json={"user_id": user_id, "lease_id": lease_id or None},
                    headers=_identity_headers(user_id),
                )
        except Exception as exc:
            logger.error("billing release_slot request failed user=%s error=%s", user_id, exc)


proxy_handler_instance = DeepTutorQuotaCallback()
