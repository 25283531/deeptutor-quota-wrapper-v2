"""
DeepTutor 原生账号身份解析工具
自动从同域 Cookie 或前端悬浮球透传的 Authorization Bearer JWT 中提取 user_id。
"""

import base64
import json
from typing import Optional
from urllib.parse import unquote
from fastapi import Request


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


def resolve_native_user_id(request: Request, fallback_user_id: Optional[str] = None) -> Optional[str]:
    """按优先级自动识别 DeepTutor 原生登录用户。"""
    # 1. 上游显式 Header
    for h_name in ("x-deeptutor-user", "x-forwarded-user", "x-user-id"):
        val = request.headers.get(h_name)
        if val and val.strip():
            return val.strip()

    # 2. Authorization: Bearer <jwt>（悬浮球和 /vip 页面会自动从 localStorage 读取并附带）
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        uid = _pick_uid(_decode_jwt_payload(auth_header[7:]))
        if uid:
            return uid

    # 3. 同域 Cookie（兼容 PocketBase pb_auth 及 DeepTutor 原生 Cookie）
    for c_name in ("pb_auth", "deeptutor_token", "access_token", "auth_token", "token", "session"):
        val = request.cookies.get(c_name)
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

    # 4. 调试兜底（如显式传入 user_id 参数）
    if fallback_user_id and fallback_user_id.strip():
        return fallback_user_id.strip()

    return None
