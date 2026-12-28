"""
DeepTutor 身份认证工具（验签版）

只接受两类可信身份来源：
1. 服务间签名身份头 X-DT-Internal-Identity（INTERNAL_API_SECRET 的 HMAC-SHA256，短时有效）；
2. 经 DEEPTUTOR_JWT_SECRET 验签通过的 DeepTutor 原生 JWT（Authorization Bearer 或 Cookie）。

任何客户端自报 Header（X-User-Id / X-Forwarded-User / X-DeepTutor-User）、
?user_id= 查询参数、未验签 JWT payload 均不再被信任。
"""

import base64
import hashlib
import hmac
import json
import time
import uuid
from typing import Optional
from urllib.parse import unquote

from fastapi import Request

from . import config as _cfg
from .config import (
    DEEPTUTOR_JWT_ALG,
    DEEPTUTOR_JWT_SECRET,
    IDENTITY_TOKEN_TTL_SECONDS,
    INTERNAL_API_SECRET,
)

IDENTITY_HEADER = "x-dt-internal-identity"
_JWT_DIGESTS = {
    "HS256": hashlib.sha256,
    "HS384": hashlib.sha384,
    "HS512": hashlib.sha512,
}
_JWT_LEEWAY_SECONDS = 30
_COOKIE_NAMES = ("dt_token", "pb_auth", "deeptutor_token", "access_token", "auth_token", "token", "session")


def _b64url_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _pick_uid(payload: dict) -> str:
    """canonical uid 单 claim（批H2）：只认配置 claim（默认 sub），不再
    多 claim 优先级兜底，避免同一用户多主体/claim 混淆。存量迁移提醒
    见 config.DEEPTUTOR_JWT_UID_CLAIM 注释。值仅接受 str/int（拒 bool/
    dict/list），裁剪后长度 1~128 且无控制字符。"""
    val = payload.get(_cfg.DEEPTUTOR_JWT_UID_CLAIM)
    if isinstance(val, bool) or not isinstance(val, (str, int)):
        return ""
    uid = str(val).strip()
    if not uid or len(uid) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in uid):
        return ""
    return uid


def verify_jwt(token: str) -> Optional[dict]:
    """校验 DeepTutor 原生 JWT 签名/时效，通过则返回 payload，否则返回 None。"""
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
        # exp 必填（批H2）：无 exp 的永不过期 token 一律拒绝；exp 须为数值
        exp = payload.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            return None
        if now > float(exp) + _JWT_LEEWAY_SECONDS:
            return None
        # iss/aud 配置化校验：配置后必须精确匹配；为空不校验（不误 claim）
        if _cfg.DEEPTUTOR_JWT_ISSUER and str(payload.get("iss") or "") != _cfg.DEEPTUTOR_JWT_ISSUER:
            return None
        if _cfg.DEEPTUTOR_JWT_AUDIENCE:
            aud = payload.get("aud")
            auds = aud if isinstance(aud, list) else [aud]
            if _cfg.DEEPTUTOR_JWT_AUDIENCE not in [str(a) for a in auds]:
                return None
        nbf = payload.get("nbf")
        if nbf is not None and (isinstance(nbf, bool) or not isinstance(nbf, (int, float))):
            return None
        if nbf is not None and now + _JWT_LEEWAY_SECONDS < float(nbf):
            return None
        return payload
    except Exception:
        return None


def make_internal_identity(user_id: str, feature: str = "") -> str:
    """签发服务间短时身份令牌。无功能标签 v1.<uid>.<ts>.<nonce>.<sig>；
    带功能标签（批2）v2.<uid>.<feature>.<ts>.<nonce>.<sig>，功能进签名防伪。"""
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


def verify_internal_identity_claims(token, ttl=None):
    """校验签名身份令牌，返回 (user_id, feature)；失败 (None, "")。
    v1 无功能标签 feature=""；v2 功能标签经签名校验后才可信。"""
    if not INTERNAL_API_SECRET or not token:
        return None, ""
    if not token.isascii():
        return None, ""
    try:
        parts = token.strip().split(".")
        if parts[0] == "v1" and len(parts) == 5:
            _, uid_b64, ts_str, nonce, sig = parts
            feat = ""
            msg = f"v1.{uid_b64}.{ts_str}.{nonce}".encode("ascii")
        elif parts[0] == "v2" and len(parts) == 6:
            _, uid_b64, feat, ts_str, nonce, sig = parts
            if not feat or len(feat) > 32 or not feat.replace("_", "").isalnum():
                return None, ""
            msg = f"v2.{uid_b64}.{feat}.{ts_str}.{nonce}".encode("ascii")
        else:
            return None, ""
        ts = int(ts_str)
        window = IDENTITY_TOKEN_TTL_SECONDS if ttl is None else ttl
        if abs(time.time() - ts) > max(1, window):
            return None, ""
        if not nonce or len(nonce) > 64:
            return None, ""
        expected = hmac.new(INTERNAL_API_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None, ""
        uid = _b64url_decode(uid_b64).decode("utf-8").strip()
        if not uid or len(uid) > 128:
            return None, ""
        return uid, feat
    except Exception:
        return None, ""


def verify_internal_identity(token: Optional[str], ttl: Optional[int] = None) -> Optional[str]:
    """校验服务间签名身份令牌，返回 user_id；任何校验失败返回 None。"""
    return verify_internal_identity_claims(token, ttl)[0]


def _uid_from_jwt_token(token: str) -> Optional[str]:
    payload = verify_jwt(token)
    if not payload:
        return None
    uid = _pick_uid(payload)
    return uid or None


def resolve_authenticated_user(request: Request) -> Optional[str]:
    """仅从已验签身份中解析当前用户；无法验证时返回 None。"""
    # 1. 内部服务签名身份头（显式携带但非法时直接拒绝，不再降级尝试）
    signed = request.headers.get(IDENTITY_HEADER)
    if signed:
        return verify_internal_identity(signed) or None
    # 非 ASCII Authorization 头直接拒绝（JWT 为 ASCII），不崩不绕过
    raw_auth = request.headers.get("authorization") or ""
    if raw_auth and not raw_auth.isascii():
        return None

    # 2. Authorization: Bearer <已验签 JWT>
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        uid = _uid_from_jwt_token(auth_header[7:])
        if uid:
            return uid

    # 3. 同域 Cookie：仅接受可验签的 JWT（JSON 包装则取其中的 token 字段）
    for c_name in _COOKIE_NAMES:
        raw = request.cookies.get(c_name)
        if not raw:
            continue
        decoded = unquote(raw)
        token = None
        if decoded.startswith("{"):
            try:
                obj = json.loads(decoded)
                if isinstance(obj, dict) and isinstance(obj.get("token"), str):
                    token = obj["token"]
            except Exception:
                token = None
        else:
            token = decoded
        if token:
            uid = _uid_from_jwt_token(token)
            if uid:
                return uid

    return None
