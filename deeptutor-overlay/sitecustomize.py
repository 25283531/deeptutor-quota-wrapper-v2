"""
DeepTutor 零侵入外挂启动钩子 (sitecustomize.py) - v2 原生账号适配版
-------------------------------------------------------------------
1. 自动从 DeepTutor 原生登录态提取用户 ID（兼容 Header / Bearer JWT / Cookie / WS Query）。
2. 对话/推理入口路由触发事前余额熔断，余额不足返回 HTTP 402 / WS 4002。
3. 通过 contextvars.ContextVar 将 user_id 透传到所有异步多 Agent 协程，
   并在 httpx 出站请求发往内部 LLM 代理时自动附带 X-DeepTutor-User 请求头。
"""

import base64
import contextvars
import json
import logging
import os
from urllib.parse import parse_qs, unquote

logger = logging.getLogger("deeptutor.quota_hook")

current_user_id: contextvars.ContextVar[str] = contextvars.ContextVar("dt_user_id", default="")
_bypass_hook: contextvars.ContextVar[bool] = contextvars.ContextVar("dt_bypass_hook", default=False)

QUOTA_ENABLED = os.getenv("DEEPTUTOR_QUOTA_ENABLED", "0") == "1"
BILLING_SERVICE_URL = os.getenv("BILLING_SERVICE_URL", "http://billing-service:8090").rstrip("/")
INTERNAL_API_SECRET = os.getenv("INTERNAL_API_SECRET", "")
LLM_PROXY_HOSTS = {
    h.strip().lower()
    for h in os.getenv("LLM_PROXY_HOSTS", "litellm,new-api,one-api").split(",")
    if h.strip()
}
GUARD_PATH_PREFIXES = tuple(
    p.strip()
    for p in os.getenv(
        "QUOTA_GUARD_PATHS",
        "/api/chat,/api/v1/chat,/api/solve,/api/research,/api/question,/ws,/api/ws",
    ).split(",")
    if p.strip()
)
ALLOW_ANONYMOUS = os.getenv("QUOTA_ALLOW_ANONYMOUS", "true").lower() == "true"
ANONYMOUS_USER_ID = os.getenv("QUOTA_ANONYMOUS_USER_ID", "anonymous")


def _decode_jwt_payload(token: str) -> dict:
    try:
        parts = token.strip().split(".")
        if len(parts) < 2:
            return {}
        payload_b64 = parts[1]
        padding = "=" * (-len(payload_b64) % 4)
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _pick_uid(payload: dict) -> str:
    for key in ("sub", "user_id", "uid", "id", "username", "email"):
        val = payload.get(key)
        if val:
            return str(val).strip()
    return ""


def _extract_user_id_from_scope(scope: dict) -> str:
    headers = {
        k.decode("latin-1").lower(): v.decode("latin-1")
        for k, v in scope.get("headers", [])
    }

    # 1. 显式透传 Header
    for h_name in ("x-deeptutor-user", "x-forwarded-user", "x-user-id"):
        if headers.get(h_name):
            return headers[h_name].strip()

    # 2. Authorization: Bearer <jwt>
    auth_header = headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        uid = _pick_uid(_decode_jwt_payload(auth_header[7:]))
        if uid:
            return uid

    # 3. Cookie（兼容 PocketBase pb_auth、DeepTutor 原生 JWT Cookie）
    cookie_header = headers.get("cookie", "")
    if cookie_header:
        cookies = {}
        for item in cookie_header.split(";"):
            if "=" in item:
                k, v = item.split("=", 1)
                cookies[k.strip()] = v.strip()
        for c_name in ("pb_auth", "deeptutor_token", "access_token", "auth_token", "token", "session"):
            val = cookies.get(c_name)
            if not val:
                continue
            decoded_val = unquote(val)
            if decoded_val.startswith("{"):
                try:
                    obj = json.loads(decoded_val)
                    if isinstance(obj, dict):
                        model = obj.get("model") or obj.get("record") or obj.get("user") or {}
                        if isinstance(model, dict):
                            uid = _pick_uid(model)
                            if uid:
                                return uid
                        if obj.get("token"):
                            uid = _pick_uid(_decode_jwt_payload(obj["token"]))
                            if uid:
                                return uid
                except Exception:
                    pass
            else:
                uid = _pick_uid(_decode_jwt_payload(decoded_val))
                if uid:
                    return uid

    # 4. WebSocket / Query 参数
    query_bytes = scope.get("query_string", b"")
    if query_bytes:
        qs = parse_qs(query_bytes.decode("latin-1"))
        if qs.get("user_id"):
            return qs["user_id"][0].strip()
        for q_key in ("token", "access_token"):
            if qs.get(q_key):
                uid = _pick_uid(_decode_jwt_payload(qs[q_key][0]))
                if uid:
                    return uid

    return ANONYMOUS_USER_ID if ALLOW_ANONYMOUS else ""


async def _check_quota_pre_request(user_id: str) -> tuple[bool, str]:
    import httpx

    token = _bypass_hook.set(True)
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.post(
                f"{BILLING_SERVICE_URL}/internal/check",
                json={"user_id": user_id},
                headers={"X-Internal-Secret": INTERNAL_API_SECRET},
            )
            if resp.status_code == 200:
                data = resp.json()
                return bool(data.get("allowed", False)), data.get("reason", "")
            return False, f"计费服务异常 (HTTP {resp.status_code})"
    except Exception as exc:
        logger.warning("调用计费服务失败，降级放行: %s", exc)
        return True, "billing_unreachable_fallback"
    finally:
        _bypass_hook.reset(token)


class QuotaContextASGIMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        user_id = _extract_user_id_from_scope(scope)

        if any(path.startswith(prefix) for prefix in GUARD_PATH_PREFIXES):
            if not user_id:
                await self._reject(scope_type, send, 401, "请先登录 DeepTutor 账号后再使用")
                return
            allowed, reason = await _check_quota_pre_request(user_id)
            if not allowed:
                await self._reject(
                    scope_type,
                    send,
                    402,
                    reason or "Token 额度已用尽，请点击右下角悬浮球或前往 /vip 升级会员",
                )
                return

        ctx_token = current_user_id.set(user_id)
        try:
            await self.app(scope, receive, send)
        finally:
            current_user_id.reset(ctx_token)

    @staticmethod
    async def _reject(scope_type: str, send, status_code: int, message: str):
        if scope_type == "http":
            body = json.dumps(
                {"detail": message, "code": "QUOTA_EXCEEDED", "upgrade_url": "/vip"},
                ensure_ascii=False,
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": status_code,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode("latin-1")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
        elif scope_type == "websocket":
            await send({"type": "websocket.close", "code": 4002, "reason": message[:120]})


def _patch_httpx():
    try:
        import httpx
    except ImportError:
        return

    if getattr(httpx.AsyncClient.send, "_dt_quota_patched", False):
        return

    orig_async_send = httpx.AsyncClient.send
    orig_sync_send = httpx.Client.send

    def _inject_headers(request):
        if _bypass_hook.get():
            return
        host = (request.url.host or "").lower()
        if host in LLM_PROXY_HOSTS:
            uid = current_user_id.get()
            if uid:
                request.headers["X-DeepTutor-User"] = uid

    async def patched_async_send(self, request, *args, **kwargs):
        _inject_headers(request)
        return await orig_async_send(self, request, *args, **kwargs)

    def patched_sync_send(self, request, *args, **kwargs):
        _inject_headers(request)
        return orig_sync_send(self, request, *args, **kwargs)

    patched_async_send._dt_quota_patched = True
    patched_sync_send._dt_quota_patched = True
    httpx.AsyncClient.send = patched_async_send
    httpx.Client.send = patched_sync_send


def _patch_fastapi():
    try:
        import fastapi
    except ImportError:
        return

    if getattr(fastapi.FastAPI.__init__, "_dt_quota_patched", False):
        return

    orig_init = fastapi.FastAPI.__init__

    def patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self.add_middleware(QuotaContextASGIMiddleware)

    patched_init._dt_quota_patched = True
    fastapi.FastAPI.__init__ = patched_init


if QUOTA_ENABLED:
    _patch_httpx()
    _patch_fastapi()
