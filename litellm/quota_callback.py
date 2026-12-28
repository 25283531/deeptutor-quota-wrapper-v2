"""LiteLLM 自定义回调插件 (quota_callback.py)

身份来源仅接受由 DeepTutor overlay 使用 INTERNAL_API_SECRET 签名的短时身份头
X-DT-Internal-Identity；不再信任客户端自报头、body user 字段或未验签令牌。

计费可靠性：
- 成功回调优先使用 response_obj.usage；流式响应缺少 usage 时基于 prompt/response 文本估算 Token，避免只扣 1 Token
- 扣费失败（网络异常/非 2xx）自动指数退避重试，耗尽重试后写入死信 JSONL 文件并记录错误日志
- 缺少 request_id 时使用 pre_call 阶段生成的稳定扣费 ID，保证重试与幂等去重使用同一个键
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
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
DEDUCT_MAX_RETRIES = int(os.getenv("DEDUCT_MAX_RETRIES", "5") or "5")
DEDUCT_RETRY_BASE_SECONDS = float(os.getenv("DEDUCT_RETRY_BASE_SECONDS", "1.0") or "1.0")
# 审计 M-4：死信默认落持久卷（compose 挂载 ${DATA_ROOT}/litellm -> /data/litellm），
# 不再默认 /tmp（容器重建即丢）；重放工具留批H3
DEDUCT_DEAD_LETTER_PATH = os.getenv(
    "DEDUCT_DEAD_LETTER_PATH", "/data/litellm/dt_deduct_dead_letter.jsonl"
)
# 租约续期（批H2）：长流式期间周期 refresh_slot，间隔须小于 LEASE_TTL
# （启动校验，不满足拒绝启动）；单租约最大总时长/最大续期次数超限
# 停续期任务告警（服务端同口径封顶释放，防僵尸长流式永久占槽）
LEASE_TTL_SECONDS = float(os.getenv("LEASE_TTL_SECONDS", "300") or "300")
LEASE_REFRESH_INTERVAL_SECONDS = float(os.getenv("LEASE_REFRESH_INTERVAL_SECONDS", "60") or "60")
LEASE_MAX_LIFETIME_SECONDS = float(os.getenv("LEASE_MAX_LIFETIME_SECONDS", "3600") or "3600")
LEASE_MAX_REFRESH_COUNT = int(os.getenv("LEASE_MAX_REFRESH_COUNT", "60") or "60")


def validate_lease_refresh_config() -> None:
    if LEASE_REFRESH_INTERVAL_SECONDS <= 0 or LEASE_REFRESH_INTERVAL_SECONDS >= LEASE_TTL_SECONDS:
        raise RuntimeError(
            f"LEASE_REFRESH_INTERVAL_SECONDS={LEASE_REFRESH_INTERVAL_SECONDS} 必须大于 0 且小于 "
            f"LEASE_TTL_SECONDS={LEASE_TTL_SECONDS}：请在 .env 中修正（如 60）后重启"
        )
    if LEASE_MAX_LIFETIME_SECONDS < LEASE_TTL_SECONDS:
        raise RuntimeError(
            f"LEASE_MAX_LIFETIME_SECONDS={LEASE_MAX_LIFETIME_SECONDS} 不得小于 "
            f"LEASE_TTL_SECONDS={LEASE_TTL_SECONDS}：请在 .env 中修正（如 3600）后重启"
        )
    if LEASE_MAX_REFRESH_COUNT < 1:
        raise RuntimeError("LEASE_MAX_REFRESH_COUNT 必须不少于 1：请在 .env 中修正（如 60）后重启")


validate_lease_refresh_config()
# 单请求最大输出（敞口公式）：pre_call 钳制 max_tokens，缺省也注入上限
MAX_SINGLE_REQUEST_OUTPUT_TOKENS = int(os.getenv("MAX_SINGLE_REQUEST_OUTPUT_TOKENS", "32000") or "32000")


def ensure_dead_letter_writable(path: str = None) -> bool:
    """启动校验死信目录可写（M-4）：建目录+探针写入；不可写明确告警
    并返回 False（不静默丢死信；是否 fail-closed 由部署决定，默认告警
    继续运行避免计费网关整体不可用，/health 巡检应关注该日志）。"""
    target = path or DEDUCT_DEAD_LETTER_PATH
    try:
        directory = os.path.dirname(os.path.abspath(target))
        os.makedirs(directory, exist_ok=True)
        probe = os.path.join(directory, ".dead_letter_write_probe")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        return True
    except Exception as exc:
        logger.error(
            "deduct dead letter path not writable path=%s error=%s; "
            "check DEDUCT_DEAD_LETTER_PATH volume mount/permissions",
            target, exc,
        )
        return False


def _b64url_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _make_identity_token(user_id: str, feature: str = "") -> str:
    if not INTERNAL_API_SECRET or not user_id:
        return ""
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    uid_b64 = _b64url_encode(user_id.encode("utf-8"))
    feat = (feature or "").strip().lower()
    if feat:
        msg = f"v2.{uid_b64}.{feat}.{ts}.{nonce}".encode("ascii")
        sig = hmac.new(INTERNAL_API_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        return f"v2.{uid_b64}.{feat}.{ts}.{nonce}.{sig}"
    msg = f"v1.{uid_b64}.{ts}.{nonce}".encode("ascii")
    sig = hmac.new(INTERNAL_API_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"v1.{uid_b64}.{ts}.{nonce}.{sig}"


def _verify_identity_claims(token: str):
    """返回 (user_id, feature)；v2 功能标签进签名（批2），v1 feature=""。"""
    if not INTERNAL_API_SECRET or not token:
        return "", ""
    try:
        parts = token.strip().split(".")
        if parts[0] == "v2" and len(parts) == 6:
            _, uid_b64, feat, ts_str, nonce, sig = parts
            msg = f"v2.{uid_b64}.{feat}.{ts_str}.{nonce}".encode("ascii")
        elif parts[0] == "v1" and len(parts) == 5:
            _, uid_b64, ts_str, nonce, sig = parts
            feat = ""
            msg = f"v1.{uid_b64}.{ts_str}.{nonce}".encode("ascii")
        else:
            return "", ""
        ts = int(ts_str)
        if abs(time.time() - ts) > max(1, IDENTITY_TTL_SECONDS):
            return "", ""
        if not nonce or len(nonce) > 64:
            return "", ""
        expected = hmac.new(INTERNAL_API_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return "", ""
        uid = _b64url_decode(uid_b64).decode("utf-8").strip()
        if not uid or len(uid) > 128:
            return "", ""
        return uid, feat
    except Exception:
        return "", ""


def _verify_identity_token(token: str) -> str:
    return _verify_identity_claims(token)[0]


def _identity_headers(user_id: str, feature: str = "") -> dict:
    headers = {"X-Internal-Secret": INTERNAL_API_SECRET}
    token = _make_identity_token(user_id, feature)
    if token:
        headers["X-DT-Internal-Identity"] = token
    return headers


def _signed_headers(user_id: str, path: str, body: bytes, feature: str = "") -> dict:
    """内部请求头：密钥+签名身份+防重放签名（批H2，绑定路径/body）。"""
    headers = _identity_headers(user_id, feature)
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    msg = f"{ts}.{nonce}.POST.{path}.".encode("ascii") + hashlib.sha256(body or b"").hexdigest().encode("ascii")
    headers["X-DT-Timestamp"] = ts
    headers["X-DT-Nonce"] = nonce
    headers["X-DT-Signature"] = hmac.new(
        INTERNAL_API_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    headers["Content-Type"] = "application/json"
    return headers


def _post_body(payload: dict) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sign_metadata(meta: dict) -> dict:
    """metadata 计费字段签名（批H2）：dt_* 字段不可信，须 HMAC 签名才作
    计费依据；客户端伪造 metadata 无签名一律忽略。"""
    msg = "|".join(str(meta.get(k, "")) for k in
                   ("dt_user_id", "dt_lease_id", "dt_deduct_id", "dt_prompt_est", "dt_feature"))
    meta["dt_meta_sig"] = hmac.new(
        INTERNAL_API_SECRET.encode("utf-8"), msg.encode("utf-8"),
        hashlib.sha256).hexdigest()
    return meta


def _metadata_trusted(meta: dict) -> bool:
    if not INTERNAL_API_SECRET or not isinstance(meta, dict):
        return False
    sig = str(meta.get("dt_meta_sig") or "")
    if not sig:
        return False
    msg = "|".join(str(meta.get(k, "")) for k in
                   ("dt_user_id", "dt_lease_id", "dt_deduct_id", "dt_prompt_est", "dt_feature"))
    expected = hmac.new(INTERNAL_API_SECRET.encode("utf-8"),
                        msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def _candidate_headers(data: dict) -> dict:
    """身份头只取 proxy_server_request.headers（批H2）：metadata 里的
    headers 为客户端可控字段，不作计费依据。"""
    if not isinstance(data, dict):
        return {}
    proxy = data.get("proxy_server_request") or {}
    headers = proxy.get("headers") if isinstance(proxy, dict) else None
    return headers if isinstance(headers, dict) else {}


def _is_embedding_call(call_type=None, data: dict = None) -> bool:
    """真向量化判定（小江 N2 必改 + N3 call_type 注入修复）：只信
    LiteLLM 框架传入的 call_type 参数（embedding/aembedding）。
    请求体 data 里的 call_type 是客户端可控字段，绝不作判定依据
    ——否则 chat 请求注入 call_type=embedding 即可冒领向量化
    功能标签（倍率/最低消费口径被绕）。知识库写请求内的 chat
    调用不误标，后台异步向量化由框架 call_type 打标不漏标。"""
    ct = str(call_type or "").strip().lower()
    return ct in ("embedding", "aembedding")


def _extract_identity(data: dict):
    headers = _candidate_headers(data)
    token = ""
    for key, value in headers.items():
        if str(key).lower() == IDENTITY_HEADER:
            token = str(value or "")
            break
    if not token:
        return "", ""
    return _verify_identity_claims(token)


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


# -------------------- Token 估算（流式 usage 缺失时兜底） --------------------

def _estimate_tokens(text: str) -> int:
    """粗略估算 Token：CJK 字符按 1 Token/字，其它字符按 4 字符/Token。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if ord(ch) > 0x2E80)
    other = len(text) - cjk
    return max(1, cjk + math.ceil(other / 4.0))


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for chunk in content:
            if isinstance(chunk, str):
                parts.append(chunk)
            elif isinstance(chunk, dict):
                txt = chunk.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "".join(parts)
    return ""


def _messages_text(messages) -> str:
    if isinstance(messages, str):
        return messages
    if not isinstance(messages, list):
        return ""
    parts = []
    for item in messages:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            parts.append(_content_text(item.get("content")))
    return "\n".join(p for p in parts if p)


def _choices_text(choices) -> str:
    if not isinstance(choices, (list, tuple)):
        return ""
    parts = []
    for choice in choices:
        if isinstance(choice, dict):
            message = choice.get("message") or choice.get("delta") or {}
        else:
            message = getattr(choice, "message", None) or getattr(choice, "delta", None)
        if isinstance(message, dict):
            parts.append(_content_text(message.get("content")))
        elif message is not None:
            parts.append(_content_text(getattr(message, "content", None)))
    return "".join(p for p in parts if p)


def _response_text(response_obj) -> str:
    if isinstance(response_obj, dict):
        return _choices_text(response_obj.get("choices"))
    return _choices_text(getattr(response_obj, "choices", None))


def _usage_numbers(usage):
    if usage is None:
        return None
    if isinstance(usage, dict):
        prompt = int(usage.get("prompt_tokens", 0) or 0)
        completion = int(usage.get("completion_tokens", 0) or 0)
        total = int(usage.get("total_tokens", 0) or (prompt + completion))
        return prompt, completion, total
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    total = int(getattr(usage, "total_tokens", 0) or (prompt + completion))
    return prompt, completion, total


def _get_usage(response_obj, kwargs: dict):
    candidates = [getattr(response_obj, "usage", None)]
    if isinstance(response_obj, dict):
        candidates.append(response_obj.get("usage"))
    for key in ("original_response", "response_obj"):
        obj = kwargs.get(key)
        if obj is None:
            continue
        candidates.append(obj.get("usage") if isinstance(obj, dict) else getattr(obj, "usage", None))
    for usage in candidates:
        if usage is not None:
            return usage
    return None


class DeepTutorQuotaCallback(CustomLogger):
    def __init__(self):
        self._retry_tasks = set()
        self._lease_refresh_tasks = {}
        self.dead_letter_writable = ensure_dead_letter_writable()

    @staticmethod
    def _resolve_event_context(kwargs: dict):
        """返回 (user_id, lease_id, prompt_est, deduct_id, feature)。"""
        params = kwargs.get("litellm_params") or {}
        uid = ""
        lease_id = ""
        deduct_id = ""
        prompt_est = 0
        feature = ""
        metas = []
        if isinstance(params, dict) and isinstance(params.get("metadata"), dict):
            metas.append(params["metadata"])
        if isinstance(kwargs.get("metadata"), dict):
            metas.append(kwargs["metadata"])
        for meta in metas:
            if not _metadata_trusted(meta):
                continue  # 未签名 metadata 不作计费依据（批H2）
            if not uid:
                uid = meta.get("dt_user_id") or ""
            if not lease_id:
                lease_id = meta.get("dt_lease_id") or ""
            if not deduct_id:
                deduct_id = meta.get("dt_deduct_id") or ""
            if not feature:
                feature = meta.get("dt_feature") or ""
            if not prompt_est:
                try:
                    prompt_est = int(meta.get("dt_prompt_est") or 0)
                except (TypeError, ValueError):
                    prompt_est = 0
        if not uid or not feature:
            _uid2, _feat2 = _extract_identity(kwargs)
            uid = uid or _uid2
            feature = feature or _feat2
        if _is_embedding_call(kwargs.get("call_type"), kwargs):
            feature = "embedding"  # 成功事件同样按真向量化打标
        return (
            str(uid).strip() if uid else "",
            str(lease_id).strip() if lease_id else "",
            int(prompt_est or 0),
            str(deduct_id).strip() if deduct_id else "",
            str(feature).strip().lower() if feature else "",
        )

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        if not INTERNAL_API_SECRET:
            raise HTTPException(status_code=503, detail="Internal identity secret is not configured")
        if isinstance(data, dict):
            data.pop("call_type", None)  # 剥除客户端注入，防下游误读
        user_id, feature = _extract_identity(data)
        if _is_embedding_call(call_type, data):
            feature = "embedding"  # 真向量化打标，覆盖上下文标签
        if not user_id:
            raise HTTPException(status_code=401, detail="Missing or invalid internal identity")
        model = data.get("model", "")
        lease_id = uuid.uuid4().hex
        deduct_id = uuid.uuid4().hex
        prompt_source = data.get("messages")
        if prompt_source is None:
            prompt_source = data.get("prompt")
        if prompt_source is None:
            prompt_source = data.get("input")
        prompt_est = _estimate_tokens(_messages_text(prompt_source))

        # 敞口钳制：单请求最大输出上限（缺省注入、超限钳制）；
        # embedding 无输出 token，不注入 max_tokens（上游可能拒参）
        if not _is_embedding_call(call_type, data):
            try:
                requested_max = int(data.get("max_tokens") or 0)
            except (TypeError, ValueError):
                requested_max = 0
            if requested_max <= 0 or requested_max > MAX_SINGLE_REQUEST_OUTPUT_TOKENS:
                data["max_tokens"] = MAX_SINGLE_REQUEST_OUTPUT_TOKENS
        check_payload = {"user_id": user_id, "model": model,
                         "acquire_slot": True, "lease_id": lease_id,
                         "feature": feature or None}
        check_body = _post_body(check_payload)
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    f"{BILLING_SERVICE_URL}/internal/check",
                    content=check_body,
                    headers=_signed_headers(user_id, "/internal/check", check_body, feature),
                )
        except HTTPException:
            raise
        except Exception as exc:
            # fail-closed（批H2）：billing 不可达拒绝新额度消耗调用
            logger.warning("billing check unreachable, fail-closed: %s", exc)
            raise HTTPException(status_code=503, detail="Billing service unavailable")
        if resp.status_code != 200:
            raise HTTPException(status_code=503, detail="Billing service unavailable")
        result = resp.json()
        if not result.get("allowed"):
            raise HTTPException(status_code=402, detail=result.get("reason", "Quota exceeded"))

        granted_lease = str(result.get("lease_id") or lease_id)
        metadata = data.setdefault("metadata", {})
        metadata["dt_user_id"] = user_id
        metadata["dt_lease_id"] = granted_lease
        metadata["dt_deduct_id"] = deduct_id
        metadata["dt_prompt_est"] = prompt_est
        metadata["dt_feature"] = feature
        _sign_metadata(metadata)
        self._start_lease_refresh(user_id, granted_lease)
        return data

    async def _post_deduct(self, user_id: str, payload: dict):
        body = _post_body(payload)
        async with httpx.AsyncClient(timeout=5.0) as client:
            return await client.post(
                f"{BILLING_SERVICE_URL}/internal/deduct",
                content=body,
                headers=_signed_headers(user_id, "/internal/deduct", body, str(payload.get("feature") or "")),
            )

    def _start_lease_refresh(self, user_id: str, lease_id: str) -> None:
        """长流式租约续期（批H2）：周期 refresh_slot 直到成功/失败事件
        取消；租约过期释放后 refresh 返回 False 则停并告警。"""
        if not lease_id or lease_id in self._lease_refresh_tasks:
            return
        try:
            task = asyncio.create_task(self._lease_refresh_loop(user_id, lease_id))
        except RuntimeError:
            return
        self._lease_refresh_tasks[lease_id] = task

    def _stop_lease_refresh(self, lease_id: str) -> None:
        task = self._lease_refresh_tasks.pop(lease_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _lease_refresh_loop(self, user_id: str, lease_id: str):
        interval = max(0.05, float(LEASE_REFRESH_INTERVAL_SECONDS))
        started = time.monotonic()
        refreshes = 0
        try:
            while True:
                await asyncio.sleep(interval)
                if (refreshes >= LEASE_MAX_REFRESH_COUNT
                        or time.monotonic() - started >= LEASE_MAX_LIFETIME_SECONDS):
                    logger.error(
                        "lease refresh cap exceeded, stop refreshing user=%s "
                        "lease=%s refreshes=%s max_lifetime=%ss max_refresh=%s",
                        user_id, lease_id, refreshes,
                        LEASE_MAX_LIFETIME_SECONDS, LEASE_MAX_REFRESH_COUNT)
                    return
                payload = {"user_id": user_id, "lease_id": lease_id}
                body = _post_body(payload)
                try:
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        resp = await client.post(
                            f"{BILLING_SERVICE_URL}/internal/refresh_slot",
                            content=body,
                            headers=_signed_headers(user_id, "/internal/refresh_slot", body),
                        )
                    if resp.status_code != 200 or not resp.json().get("refreshed"):
                        logger.error("lease refresh failed user=%s lease=%s status=%s",
                                     user_id, lease_id, resp.status_code)
                        return
                    refreshes += 1
                    if refreshes >= LEASE_MAX_REFRESH_COUNT:
                        logger.error(
                            "lease refresh cap exceeded, stop refreshing "
                            "user=%s lease=%s refreshes=%s max_refresh=%s",
                            user_id, lease_id, refreshes, LEASE_MAX_REFRESH_COUNT)
                        return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("lease refresh error user=%s lease=%s: %s",
                                   user_id, lease_id, exc)
        except asyncio.CancelledError:
            pass
        finally:
            self._lease_refresh_tasks.pop(lease_id, None)

    def _dead_letter(self, user_id: str, payload: dict, error) -> None:
        record = {
            "ts": int(time.time()),
            "user_id": user_id,
            "payload": payload,
            "error": str(error)[:500],
        }
        try:
            os.makedirs(os.path.dirname(os.path.abspath(DEDUCT_DEAD_LETTER_PATH)),
                        exist_ok=True)
            with open(DEDUCT_DEAD_LETTER_PATH, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.error("failed to persist deduct dead letter user=%s error=%s record=%s", user_id, exc, record)

    async def _dispatch_deduct(self, user_id: str, payload: dict, attempt: int = 0):
        try:
            resp = await self._post_deduct(user_id, payload)
            if resp.status_code >= 400:
                body = getattr(resp, "text", "")[:200]
                raise RuntimeError(f"status={resp.status_code} body={body}")
            if attempt > 0:
                logger.info(
                    "billing deduct retry succeeded user=%s attempt=%s request_id=%s",
                    user_id,
                    attempt,
                    payload.get("request_id"),
                )
            return
        except Exception as exc:
            if attempt >= DEDUCT_MAX_RETRIES:
                logger.error(
                    "billing deduct failed after %s retries user=%s request_id=%s error=%s",
                    attempt,
                    user_id,
                    payload.get("request_id"),
                    exc,
                )
                await asyncio.to_thread(self._dead_letter, user_id, payload, exc)  # M-3 同步文件写移出事件循环
                return
            delay = max(0.01, DEDUCT_RETRY_BASE_SECONDS * (2 ** attempt))
            logger.warning(
                "billing deduct attempt %s failed, retry in %.2fs user=%s request_id=%s error=%s",
                attempt,
                delay,
                user_id,
                payload.get("request_id"),
                exc,
            )
            task = asyncio.create_task(self._retry_after(user_id, payload, attempt + 1, delay))
            self._retry_tasks.add(task)
            task.add_done_callback(self._retry_tasks.discard)

    async def _retry_after(self, user_id: str, payload: dict, next_attempt: int, delay: float):
        await asyncio.sleep(delay)
        await self._dispatch_deduct(user_id, payload, attempt=next_attempt)

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        user_id, lease_id, prompt_est, deduct_id, feature = self._resolve_event_context(kwargs)
        self._stop_lease_refresh(lease_id)
        if not user_id:
            logger.warning("LiteLLM success event missing verified user identity; skip deduct")
            return
        model = kwargs.get("model") or getattr(response_obj, "model", "unknown")

        usage = _get_usage(response_obj, kwargs)
        usage_values = _usage_numbers(usage) if usage is not None else None
        if usage_values is not None:
            prompt_tokens, completion_tokens, total_tokens = usage_values
        else:
            prompt_tokens = completion_tokens = total_tokens = 0

        if total_tokens <= 0:
            # 流式响应常缺失 usage：按 prompt + 输出文本估算，绝不按 1 Token 漏计
            response_text = _response_text(response_obj)
            if prompt_tokens <= 0:
                prompt_tokens = max(0, int(prompt_est or 0))
            if completion_tokens <= 0:
                completion_tokens = _estimate_tokens(response_text)
            total_tokens = max(1, prompt_tokens + completion_tokens)
            logger.warning(
                "LiteLLM success event missing usage; using estimate user=%s model=%s prompt=%s completion=%s total=%s",
                user_id,
                model,
                prompt_tokens,
                completion_tokens,
                total_tokens,
            )

        response_id = getattr(response_obj, "id", None)
        if not response_id and isinstance(response_obj, dict):
            response_id = response_obj.get("id")
        request_id = str(response_id or deduct_id or uuid.uuid4().hex)
        payload = {
            "user_id": user_id,
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "request_id": request_id,
            "lease_id": lease_id or None,
            "feature": feature or None,
        }
        await self._dispatch_deduct(user_id, payload, attempt=0)

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        user_id, lease_id, _prompt_est, _deduct_id, _feature = self._resolve_event_context(kwargs)
        self._stop_lease_refresh(lease_id)
        if not user_id:
            logger.warning("LiteLLM failure event missing verified user identity; skip release")
            return

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                release_payload = {"user_id": user_id, "lease_id": lease_id or None}
                release_body = _post_body(release_payload)
                await client.post(
                    f"{BILLING_SERVICE_URL}/internal/release_slot",
                    content=release_body,
                    headers=_signed_headers(user_id, "/internal/release_slot", release_body),
                )
        except Exception as exc:
            logger.error("billing release_slot request failed user=%s error=%s", user_id, exc)


proxy_handler_instance = DeepTutorQuotaCallback()
