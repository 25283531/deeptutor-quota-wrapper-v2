"""测试辅助：JWT/回调签名构造、Request 构造、sitecustomize/quota_callback 模块加载。"""

import base64
import hashlib
import hmac
import importlib.util
import json
import sys
import types
from pathlib import Path
from urllib.parse import urlencode

from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]
JWT_SECRET = "c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8"
DIGESTS = {"HS256": hashlib.sha256, "HS384": hashlib.sha384, "HS512": hashlib.sha512}


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_jwt(payload: dict, secret: str = JWT_SECRET, alg: str = "HS256", header: dict = None) -> str:
    hdr = header if header is not None else {"alg": alg, "typ": "JWT"}
    signing = (
        b64url(json.dumps(hdr, separators=(",", ":")).encode("utf-8"))
        + "."
        + b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    )
    digest = DIGESTS.get(alg, hashlib.sha256)
    sig = hmac.new(secret.encode("utf-8"), signing.encode("ascii"), digest).digest()
    return signing + "." + b64url(sig)


def forged_unsigned_jwt(sub: str = "bob") -> str:
    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = b64url(json.dumps({"sub": sub}).encode())
    return f"{header}.{payload}.x"


def make_request(
    path: str = "/api/vip/me",
    method: str = "GET",
    headers: dict = None,
    query: bytes = b"",
    form: dict = None,
    body: bytes = None,
) -> Request:
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    if query and isinstance(query, str):
        query = query.encode("utf-8")
    query = query or b""
    raw_body = body
    if form is not None:
        raw_body = urlencode(form).encode("utf-8")
        hdrs.setdefault("content-type", "application/x-www-form-urlencoded")
    if raw_body is not None:
        hdrs.setdefault("content-length", str(len(raw_body)))
    raw_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in hdrs.items()]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": raw_headers,
        "query_string": query,
        "scheme": "http",
        "server": ("test", 80),
        "client": ("127.0.0.1", 12345),
        "root_path": "",
    }

    async def receive():
        return {"type": "http.request", "body": raw_body or b"", "more_body": False}

    return Request(scope, receive)


def jwt_headers(sub: str, exp_offset: int = 3600, **extra) -> dict:
    import time

    token = make_jwt({"sub": sub, "exp": int(time.time()) + exp_offset})
    hdrs = {"authorization": f"Bearer {token}"}
    hdrs.update(extra)
    return hdrs


def internal_headers(uid: str) -> dict:
    from app.auth_utils import make_internal_identity

    return {"x-dt-internal-identity": make_internal_identity(uid)}


def signed_epay_params(order_no: str, money: str = "29.90", pid: str = "1001",
                       trade_status: str = "TRADE_SUCCESS", trade_no: str = "E-TRADE-1") -> dict:
    from app import config as cfg
    from app.payment import sign_epay

    params = {
        "pid": pid,
        "trade_no": trade_no,
        "out_trade_no": order_no,
        "type": "alipay",
        "name": "测试商品",
        "money": money,
        "trade_status": trade_status,
    }
    params["sign"] = sign_epay(params, cfg.EPAY_KEY)
    params["sign_type"] = "MD5"
    return params


def signed_xunhu_params(order_no: str, total_fee: str = "99.00", appid: str = None,
                        status: str = "OD", transaction_id: str = "X-TRADE-1") -> dict:
    from app import config as cfg
    from app.payment import sign_xunhu

    params = {
        "version": "1.1",
        "appid": appid or cfg.XUNHU_APPID,
        "trade_order_id": order_no,
        "total_fee": total_fee,
        "transaction_id": transaction_id,
        "status": status,
        "time": str(int(__import__("time").time())),  # M-6 回调时间窗内
        "nonce_str": "abc123",
    }
    params["hash"] = sign_xunhu(params, cfg.XUNHU_APPSECRET)
    return params


def load_module_from_path(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_sitecustomize():
    return load_module_from_path("dt_sitecustomize_test", str(ROOT / "deeptutor-overlay" / "sitecustomize.py"))


def load_quota_callback(monkeypatch, fake_async_client_cls):
    """替换 sys.modules['httpx'] 后重新加载 quota_callback，使模块内 httpx 指向测试桩。"""
    fake_httpx = types.ModuleType("httpx")
    fake_httpx.AsyncClient = fake_async_client_cls
    fake_httpx.Client = fake_async_client_cls
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    module = load_module_from_path("dt_quota_callback_test", str(ROOT / "litellm" / "quota_callback.py"))
    return module
