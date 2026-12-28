"""
DeepTutor 零侵入外挂启动钩子 (sitecustomize.py) - v2 原生账号适配版
-------------------------------------------------------------------
1. 仅从验签通过的 DeepTutor 原生登录态（Bearer JWT / Cookie / WS token 参数）提取用户 ID。
2. 对话/推理入口路由触发事前余额熔断，余额不足返回 HTTP 402 / WS 4002。
3. 通过 contextvars.ContextVar 将 user_id 透传到所有异步多 Agent 协程，
   并在 httpx 出站请求发往内部 LLM 代理时自动附带由 INTERNAL_API_SECRET
   签名的短时身份头 X-DT-Internal-Identity（不再信任客户端自报 Header / user_id 参数）。
"""

import base64
import contextvars
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from typing import Optional
from urllib.parse import parse_qs, unquote

logger = logging.getLogger("deeptutor.quota_hook")

current_user_id: contextvars.ContextVar[str] = contextvars.ContextVar("dt_user_id", default="")
current_feature: contextvars.ContextVar[str] = contextvars.ContextVar("dt_feature", default="")
_bypass_hook: contextvars.ContextVar[bool] = contextvars.ContextVar("dt_bypass_hook", default=False)

QUOTA_ENABLED = os.getenv("DEEPTUTOR_QUOTA_ENABLED", "0") == "1"
BILLING_SERVICE_URL = os.getenv("BILLING_SERVICE_URL", "http://billing-service:8090").rstrip("/")
INTERNAL_API_SECRET = os.getenv("INTERNAL_API_SECRET", "")
DEEPTUTOR_JWT_SECRET = os.getenv("DEEPTUTOR_JWT_SECRET", "").strip()
DEEPTUTOR_JWT_ALG = os.getenv("DEEPTUTOR_JWT_ALG", "HS256").strip().upper()
# canonical uid 单 claim（批H2，与 billing 一致）。存量迁移提醒：切换前
# 核对原生签发 claim，存量 uid 由其他 claim 派生时先映射迁移或改本项。
DEEPTUTOR_JWT_UID_CLAIM = os.getenv("DEEPTUTOR_JWT_UID_CLAIM", "uid").strip() or "uid"
DEEPTUTOR_JWT_ISSUER = os.getenv("DEEPTUTOR_JWT_ISSUER", "").strip()
DEEPTUTOR_JWT_AUDIENCE = os.getenv("DEEPTUTOR_JWT_AUDIENCE", "").strip()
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
# 守卫路径→功能标签映射（批2）：顺序即优先级；/ws 通用通道登记为 chat。
# 映射表有回归测试，原版改路由先在此暴露。未映射守卫路径功能=unknown，
# billing 侧 fail-closed 拒绝，不按 1.0 静默通过。
# 存储守卫路径（批N2）：知识库写路径（POST/PUT/PATCH）写前经 billing
# /internal/storage/check 服务端预检（配额/冻结/磁盘总闸/embedding
# 预估），billing 不可达 fail-closed 拒绝新增；GET/DELETE 不经守卫
# （存量可读可删）。上游实际知识库路由须在服务器实测核对后按需
# 调整 STORAGE_GUARD_PATHS（逗号分隔前缀），未核对不得宣称全覆盖。
STORAGE_GUARD_PATHS = tuple(
    p.strip()
    for p in os.getenv(
        "STORAGE_GUARD_PATHS",
        "/api/knowledge,/api/kb,/api/v1/knowledge,/api/v1/kb",
    ).split(",")
    if p.strip()
)
_STORAGE_WRITE_METHODS = {"POST", "PUT", "PATCH"}


def is_storage_write(path: str, method: str) -> bool:
    if (method or "").upper() not in _STORAGE_WRITE_METHODS:
        return False
    return any(path.startswith(prefix) for prefix in STORAGE_GUARD_PATHS)


FEATURE_PATH_MAP = (
    ("/api/research", "research"),
    ("/api/question", "question"),
    ("/api/solve", "solve"),
    ("/api/v1/chat", "chat"),
    ("/api/chat", "chat"),
    ("/api/ws", "chat"),
    ("/ws", "chat"),
)


def feature_for_path(path: str) -> str:
    for prefix, feature in FEATURE_PATH_MAP:
        if path.startswith(prefix):
            return feature
    return "unknown"


def feature_for_outbound(path: str, current: str = "") -> str:
    """真向量化打标（小江 N2 必改）：只有实际打到 OpenAI 兼容
    /embeddings 端点的出站调用才标 embedding；知识库写请求内
    的 chat 等调用不再被整包误标 embedding（倍率/统计失真），
    后台异步向量化（无请求上下文）只要走 /embeddings 也能标上。
    """
    p = (path or "").rstrip("/").lower()
    if p.endswith("/embeddings"):
        return "embedding"
    return current or ""


ALLOW_ANONYMOUS = os.getenv("QUOTA_ALLOW_ANONYMOUS", "false").lower() == "true"
ANONYMOUS_USER_ID = os.getenv("QUOTA_ANONYMOUS_USER_ID", "anonymous")

_JWT_DIGESTS = {
    "HS256": hashlib.sha256,
    "HS384": hashlib.sha384,
    "HS512": hashlib.sha512,
}
_JWT_LEEWAY_SECONDS = 30
_COOKIE_NAMES = ("dt_token", "pb_auth", "deeptutor_token", "access_token", "auth_token", "token", "session")
_UNTRUSTED_HEADERS = {
    b"x-deeptutor-user",
    b"x-forwarded-user",
    b"x-user-id",
    b"x-dt-internal-identity",
    b"x-dt-feature",
}


def _b64url_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _pick_uid(payload: dict) -> str:
    """canonical uid 单 claim（批H2，与 billing 一致）。"""
    val = payload.get(DEEPTUTOR_JWT_UID_CLAIM)
    if isinstance(val, bool) or not isinstance(val, (str, int)):
        return ""
    uid = str(val).strip()
    if not uid or len(uid) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in uid):
        return ""
    return uid


def _verify_jwt(token: str) -> Optional[dict]:
    if not DEEPTUTOR_JWT_SECRET or not token:
        return None
    try:
        parts = token.strip().split(".")
        if len(parts) != 3:
            return None
        header_b64, payload_b64, sig_b64 = parts
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        if not isinstance(header, dict):
            return None
        alg = str(header.get("alg", "")).upper()
        if alg not in _JWT_DIGESTS or alg != DEEPTUTOR_JWT_ALG:
            return None
        expected = hmac.new(
            DEEPTUTOR_JWT_SECRET.encode("utf-8"),
            f"{header_b64}.{payload_b64}".encode("ascii"),
            _JWT_DIGESTS[alg],
        ).digest()
        if not hmac.compare_digest(expected, _b64url_decode(sig_b64)):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        now = time.time()
        exp = payload.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            return None  # exp 必填（批H2）
        if now > float(exp) + _JWT_LEEWAY_SECONDS:
            return None
        if DEEPTUTOR_JWT_ISSUER and str(payload.get("iss") or "") != DEEPTUTOR_JWT_ISSUER:
            return None
        if DEEPTUTOR_JWT_AUDIENCE:
            aud = payload.get("aud")
            auds = aud if isinstance(aud, list) else [aud]
            if DEEPTUTOR_JWT_AUDIENCE not in [str(a) for a in auds]:
                return None
        nbf = payload.get("nbf")
        if nbf is not None and (isinstance(nbf, bool) or not isinstance(nbf, (int, float))):
            return None
        if nbf is not None and now + _JWT_LEEWAY_SECONDS < float(nbf):
            return None
        return payload
    except Exception:
        return None


def _uid_from_jwt(token: str) -> str:
    payload = _verify_jwt(token)
    if not payload:
        return ""
    return _pick_uid(payload)


def _make_identity_token(user_id: str, feature: str = "") -> str:
    if not INTERNAL_API_SECRET or not user_id:
        return ""
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    uid_b64 = _b64url_encode(user_id.encode("utf-8"))
    feat = (feature or "").strip().lower()
    if feat:  # v2：功能标签进签名防伪（批2）
        msg = f"v2.{uid_b64}.{feat}.{ts}.{nonce}".encode("ascii")
        sig = hmac.new(INTERNAL_API_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        return f"v2.{uid_b64}.{feat}.{ts}.{nonce}.{sig}"
    msg = f"v1.{uid_b64}.{ts}.{nonce}".encode("ascii")
    sig = hmac.new(INTERNAL_API_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"v1.{uid_b64}.{ts}.{nonce}.{sig}"


def _internal_headers(user_id: str, feature: str = "") -> dict:
    headers = {"X-Internal-Secret": INTERNAL_API_SECRET}
    token = _make_identity_token(user_id, feature)
    if token:
        headers["X-DT-Internal-Identity"] = token
    return headers


def _signed_internal_headers(user_id: str, method: str, path: str, body: bytes, feature: str = "") -> dict:
    """内部请求头：密钥+签名身份+防重放签名（批H2，绑定方法/路径/body）。"""
    headers = _internal_headers(user_id, feature)
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    msg = f"{ts}.{nonce}.{method.upper()}.{path}.".encode("ascii") + hashlib.sha256(body or b"").hexdigest().encode("ascii")
    headers["X-DT-Timestamp"] = ts
    headers["X-DT-Nonce"] = nonce
    headers["X-DT-Signature"] = hmac.new(
        INTERNAL_API_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return headers


def _strip_untrusted_headers(scope: dict) -> dict:
    """移除客户端可能伪造的身份头，避免透传到下游应用或代理。"""
    raw_headers = scope.get("headers") or []
    scope["headers"] = [
        (k, v) for k, v in raw_headers if k.lower() not in _UNTRUSTED_HEADERS
    ]
    return scope


def _extract_user_id_from_scope(scope: dict) -> str:
    headers = {
        k.decode("latin-1").lower(): v.decode("latin-1")
        for k, v in scope.get("headers", [])
    }

    # 1. Authorization: Bearer <已验签 JWT>
    auth_header = headers.get("authorization", "")
    if auth_header and not auth_header.isascii():
        return ANONYMOUS_USER_ID if ALLOW_ANONYMOUS else ""
    if auth_header.lower().startswith("bearer "):
        uid = _uid_from_jwt(auth_header[7:])
        if uid:
            return uid

    # 2. Cookie（兼容 PocketBase pb_auth、DeepTutor 原生 JWT Cookie），仅接受可验签的 token
    cookie_header = headers.get("cookie", "")
    if cookie_header:
        cookies = {}
        for item in cookie_header.split(";"):
            if "=" in item:
                k, v = item.split("=", 1)
                cookies[k.strip()] = v.strip()
        for c_name in _COOKIE_NAMES:
            val = cookies.get(c_name)
            if not val:
                continue
            decoded_val = unquote(val)
            token = None
            if decoded_val.startswith("{"):
                try:
                    obj = json.loads(decoded_val)
                    if isinstance(obj, dict) and isinstance(obj.get("token"), str):
                        token = obj["token"]
                except Exception:
                    token = None
            else:
                token = decoded_val
            if token:
                uid = _uid_from_jwt(token)
                if uid:
                    return uid

    # 3. WebSocket 查询串：仅 WS 且已验签的 token/access_token 可用，拒绝 ?user_id= 自报身份
    query_bytes = scope.get("query_string", b"")
    if scope.get("type") == "websocket" and query_bytes:
        qs = parse_qs(query_bytes.decode("latin-1"))
        for q_key in ("token", "access_token"):
            if qs.get(q_key):
                uid = _uid_from_jwt(qs[q_key][0])
                if uid:
                    return uid

    return ANONYMOUS_USER_ID if ALLOW_ANONYMOUS else ""


async def _check_quota_pre_request(user_id: str, feature: str = "") -> tuple[bool, str]:
    import httpx

    token = _bypass_hook.set(True)
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            body = json.dumps({"user_id": user_id, "feature": feature or None}, separators=(",", ":")).encode("utf-8")
            resp = await client.post(
                f"{BILLING_SERVICE_URL}/internal/check",
                content=body,
                headers={**_signed_internal_headers(user_id, "POST", "/internal/check", body, feature),
                         "Content-Type": "application/json"},
            )
            if resp.status_code == 200:
                data = resp.json()
                return bool(data.get("allowed", False)), data.get("reason", "")
            return False, f"计费服务异常 (HTTP {resp.status_code})"
    except Exception as exc:
        # fail-closed（批H2）：billing 不可达拒绝新额度消耗调用；
        # 已开始流式不经此路径可完成，非守卫（非模型）页不受影响。
        logger.warning("调用计费服务失败，fail-closed 拒绝新调用: %s", exc)
        return False, "计费服务暂不可用，请稍后再试"
    finally:
        _bypass_hook.reset(token)


class StorageReservationExceeded(Exception):
    """流式写入超过 billing 预留上限，中止本次写入。"""


async def _check_storage_pre_write(user_id: str, incoming_bytes: int) -> tuple[bool, str, int]:
    """批N2 存储写前预检：billing 不可达 fail-closed 拒绝新增
    （存量读/删不经此路径）。返回 (allowed, reason, 预留上限)。
    incoming_bytes 取 Content-Length；缺失（chunked）按 0 预检，
    但预留上限（配额余量∩embedding 余额）由中间件流式计数
    强制，超顶中止，不再整包放行（小江 N2 必改）。"""
    import httpx

    token = _bypass_hook.set(True)
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            body = json.dumps(
                {"user_id": user_id, "incoming_bytes": max(0, incoming_bytes),
                 "incoming_files": 1},
                separators=(",", ":")).encode("utf-8")
            resp = await client.post(
                f"{BILLING_SERVICE_URL}/internal/storage/check",
                content=body,
                headers={**_signed_internal_headers(
                    user_id, "POST", "/internal/storage/check", body),
                    "Content-Type": "application/json"},
            )
            if resp.status_code == 200:
                data = resp.json()
                cap = data.get("reservation_bytes")
                # 旧版 billing 无预留字段时降级：有声明长度按声明
                # 长度封顶，无声明长度（chunked）拒绝（fail-closed，
                # 不按无限放行）
                if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
                    cap = incoming_bytes if incoming_bytes > 0 else -1
                return bool(data.get("allowed", False)), data.get("reason", ""), cap
            return False, f"计费服务异常 (HTTP {resp.status_code})", 0
    except Exception as exc:
        logger.warning("存储预检失败，fail-closed 拒绝新增: %s", exc)
        return False, "计费服务暂不可用，暂停新增上传，请稍后再试", 0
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

        scope = _strip_untrusted_headers(scope)
        path = scope.get("path", "")
        user_id = _extract_user_id_from_scope(scope)

        method = scope.get("method", "")
        if scope_type == "http" and is_storage_write(path, method):
            if not user_id:
                await self._reject(scope_type, send, 401, "请先登录 DeepTutor 账号后再使用")
                return
            headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                       for k, v in scope.get("headers", [])}
            try:
                incoming = int(headers.get("content-length") or 0)
            except ValueError:
                incoming = 0
            allowed, reason, cap = await _check_storage_pre_write(user_id, incoming)
            if not allowed or cap < 0:
                await self._reject(scope_type, send, 507,
                                   reason or "存储配额不足，新增已冻结",
                                   code="STORAGE_QUOTA_EXCEEDED")
                return
            # 预留流式中止（小江 N2 必改）：按 billing 预留上限
            # 流式计数请求体，chunked 无 Content-Length 或声明
            # 长度造假时超顶即中止，不等整包落盘后才发现超限。
            # 已写入的半成品不自动删（冻结不删口径），下次扫描
            # 核算计入用量。
            seen = 0
            response_started = False

            async def counting_receive():
                nonlocal seen
                message = await receive()
                if message.get("type") == "http.request":
                    seen += len(message.get("body") or b"")
                    if seen > cap:
                        raise StorageReservationExceeded(
                            f"streamed {seen} > reservation {cap}")
                return message

            async def tracking_send(message):
                nonlocal response_started
                if message.get("type") == "http.response.start":
                    response_started = True
                await send(message)

            # 真向量化打标：本请求不再整包标 embedding，出站
            # /embeddings 调用由 feature_for_outbound 单独打标
            ctx_token = current_user_id.set(user_id)
            feat_token = current_feature.set("")
            try:
                await self.app(scope, counting_receive, tracking_send)
            except StorageReservationExceeded:
                logger.warning(
                    "存储预留流式中止 user=%s seen=%s cap=%s", user_id, seen, cap)
                if response_started:
                    raise  # 响应已开始，只能断流
                await self._reject(scope_type, send, 507,
                                   "本次上传超过存储配额预留上限，已中止"
                                   "（存量不受影响）",
                                   code="STORAGE_QUOTA_EXCEEDED")
            finally:
                current_feature.reset(feat_token)
                current_user_id.reset(ctx_token)
            return

        feature = feature_for_path(path) if any(
            path.startswith(prefix) for prefix in GUARD_PATH_PREFIXES) else ""
        if feature:
            if not user_id:
                await self._reject(scope_type, send, 401, "请先登录 DeepTutor 账号后再使用")
                return
            allowed, reason = await _check_quota_pre_request(user_id, feature)
            if not allowed:
                await self._reject(
                    scope_type,
                    send,
                    402,
                    reason or "Token 额度已用尽，请点击右下角悬浮球或前往 /vip 升级会员",
                )
                return

        ctx_token = current_user_id.set(user_id)
        feat_token = current_feature.set(feature)
        try:
            await self.app(scope, receive, send)
        finally:
            current_feature.reset(feat_token)
            current_user_id.reset(ctx_token)

    @staticmethod
    async def _reject(scope_type: str, send, status_code: int, message: str, code: str = "QUOTA_EXCEEDED"):
        if scope_type == "http":
            body = json.dumps(
                {"detail": message, "code": code, "upgrade_url": "/vip"},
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
                token = _make_identity_token(
                    uid, feature_for_outbound(
                        request.url.path, current_feature.get()))
                if token:
                    request.headers["X-DT-Internal-Identity"] = token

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
