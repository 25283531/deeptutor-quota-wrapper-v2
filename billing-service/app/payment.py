"""
可插拔支付通道适配器：支持 Mock 本地联调 / 易支付 (Epay) / 虎皮椒 (XunhuPay)
"""

import hashlib
import hmac
import threading
import time
import uuid
from urllib.parse import quote, urlencode
import httpx

from . import config as cfg
from .config import (
    EPAY_API_URL,
    EPAY_KEY,
    EPAY_PAY_TYPE,
    EPAY_PID,
    PAYMENT_PROVIDER,
    PUBLIC_BASE_URL,
    XUNHU_API_URL,
    XUNHU_APPID,
    XUNHU_APPSECRET,
    mock_payments_allowed,
)


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def sign_epay(params: dict, key: str) -> str:
    """彩虹易支付标准 MD5 签名算法。"""
    filtered = {
        k: str(v)
        for k, v in params.items()
        if k not in ("sign", "sign_type") and v is not None and str(v) != ""
    }
    query_str = "&".join(f"{k}={filtered[k]}" for k in sorted(filtered.keys()))
    return _md5(query_str + key)


def _merchant_secret_usable(secret: str) -> bool:
    """商户密钥可用性（纵深防御）：空/占位/弱密钥恒不可验签。
    .env.example 的 your-* 为公开值，disabled 关闭期若误留，任何人
    都能用占位密钥伪造已验签回调；启动守卫拒绝之外验签亦恒 False。"""
    val = (secret or "").strip()
    return bool(val) and not cfg.is_placeholder_value(val) \
        and len(val) >= cfg.MIN_SECRET_LENGTH


def verify_epay_callback(params: dict) -> bool:
    sign = str(params.get("sign", "") or "")
    if not sign or not _merchant_secret_usable(cfg.EPAY_KEY):
        return False
    expected = sign_epay(params, cfg.EPAY_KEY).lower()
    return hmac.compare_digest(expected, sign.strip().lower())


def sign_xunhu(params: dict, appsecret: str) -> str:
    """虎皮椒标准 MD5 签名算法。"""
    filtered = {
        k: str(v)
        for k, v in params.items()
        if k != "hash" and v is not None and str(v) != ""
    }
    query_str = "&".join(f"{k}={filtered[k]}" for k in sorted(filtered.keys()))
    return _md5(query_str + appsecret)


def verify_xunhu_callback(params: dict) -> bool:
    received = str(params.get("hash", "") or "")
    if not received or not _merchant_secret_usable(cfg.XUNHU_APPSECRET):
        return False
    expected = sign_xunhu(params, cfg.XUNHU_APPSECRET).lower()
    return hmac.compare_digest(expected, received.strip().lower())


# --- mock 回调一次性 HMAC token（审计 H-3） ---
# 建单/resume 时服务端签发，绑定 order_no + amount_fen，带过期时间；
# 收银台校验（不消费），回调消费（用后失效）。无签名/过期/重放/金额或订单
# 不匹配一律拒绝。密钥复用现有服务端 INTERNAL_API_SECRET，不新增明文默认。
# 已消费 nonce 为进程内登记：重启后登记清空，但已 paid 订单履约幂等、
# 收银台拒绝已支付订单，重放不能二次发卡。
MOCK_TOKEN_TTL_SECONDS = 30 * 60
_used_mock_nonces: set = set()
_used_mock_nonces_lock = threading.Lock()


def _mock_token_signature(order_no: str, amount_fen: int, exp: int, nonce: str) -> str:
    secret = (cfg.INTERNAL_API_SECRET or "").strip()
    if not secret:
        return ""
    msg = f"mock:{order_no}:{int(amount_fen)}:{exp}:{nonce}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def make_mock_token(order_no: str, amount_fen: int, ttl_seconds: int = MOCK_TOKEN_TTL_SECONDS) -> str:
    exp = int(time.time()) + int(ttl_seconds)
    nonce = uuid.uuid4().hex
    sig = _mock_token_signature(order_no, amount_fen, exp, nonce)
    if not sig:
        raise ValueError("mock token 签发失败：INTERNAL_API_SECRET 未配置")
    return f"{exp}.{nonce}.{sig}"


def verify_mock_token(order_no: str, amount_fen: int, token: str, consume: bool = False) -> bool:
    parts = (token or "").strip().split(".")
    if len(parts) != 3:
        return False
    exp_raw, nonce, sig = parts
    try:
        exp = int(exp_raw)
    except ValueError:
        return False
    if not nonce or exp < int(time.time()):
        return False
    expected = _mock_token_signature(order_no, amount_fen, exp, nonce)
    if not expected or not hmac.compare_digest(expected, sig):
        return False
    with _used_mock_nonces_lock:
        if nonce in _used_mock_nonces:
            return False
        if consume:
            _used_mock_nonces.add(nonce)
    return True


async def create_payment_url(order_no: str, title: str, amount_fen: int,
                             provider: str = None) -> dict:
    """生成收银台跳转链接。provider 缺省用当前配置 PAYMENT_PROVIDER；
    resume 等续付通道必须显式传订单建单 provider 并先做一致性校验（H1）。"""
    provider = (provider or PAYMENT_PROVIDER or "").strip().lower()
    if provider == "disabled":
        raise ValueError("充值暂未开放（PAYMENT_PROVIDER=disabled）")
    money_yuan = f"{amount_fen / 100:.2f}"

    if provider == "mock":
        if not mock_payments_allowed():
            raise ValueError("mock 支付未启用：需 ALLOW_MOCK_PAYMENTS=true 且 PUBLIC_BASE_URL 指向本机")
        token = make_mock_token(order_no, amount_fen)
        return {
            "provider": "mock",
            "pay_url": f"/api/pay/mock_checkout?order_no={quote(order_no)}&token={quote(token)}",
        }

    if provider == "epay":
        if not (EPAY_API_URL and EPAY_PID and EPAY_KEY):
            raise ValueError("请先在 .env 中配置 EPAY_API_URL / EPAY_PID / EPAY_KEY")
        params = {
            "pid": EPAY_PID,
            "type": EPAY_PAY_TYPE,
            "out_trade_no": order_no,
            "notify_url": f"{PUBLIC_BASE_URL}/api/pay/notify/epay",
            "return_url": f"{PUBLIC_BASE_URL}/vip?paid={order_no}",
            "name": title,
            "money": money_yuan,
            "sign_type": "MD5",
        }
        params["sign"] = sign_epay(params, EPAY_KEY)
        return {
            "provider": "epay",
            "pay_url": f"{EPAY_API_URL}?{urlencode(params)}",
        }

    if provider == "xunhu":
        if not (XUNHU_APPID and XUNHU_APPSECRET):
            raise ValueError("请先在 .env 中配置 XUNHU_APPID / XUNHU_APPSECRET")
        payload = {
            "version": "1.1",
            "appid": XUNHU_APPID,
            "trade_order_id": order_no,
            "total_fee": money_yuan,
            "title": title,
            "time": str(int(time.time())),
            "notify_url": f"{PUBLIC_BASE_URL}/api/pay/notify/xunhu",
            "return_url": f"{PUBLIC_BASE_URL}/vip?paid={order_no}",
            "nonce_str": uuid.uuid4().hex[:16],
        }
        payload["hash"] = sign_xunhu(payload, XUNHU_APPSECRET)
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(XUNHU_API_URL, data=payload)
            data = resp.json()
            if str(data.get("errcode")) != "0" or not data.get("url"):
                raise ValueError(f"虎皮椒下单失败: {data}")
            return {"provider": "xunhu", "pay_url": data["url"]}

    raise ValueError(f"不支持的支付渠道: {provider}")
