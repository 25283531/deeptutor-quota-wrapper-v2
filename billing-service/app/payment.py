"""
可插拔支付通道适配器：支持 Mock 本地联调 / 易支付 (Epay) / 虎皮椒 (XunhuPay)
"""

import hashlib
import hmac
import time
import uuid
from urllib.parse import urlencode
import httpx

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


def verify_epay_callback(params: dict) -> bool:
    sign = str(params.get("sign", "") or "")
    if not sign or not EPAY_KEY:
        return False
    expected = sign_epay(params, EPAY_KEY).lower()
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
    if not received or not XUNHU_APPSECRET:
        return False
    expected = sign_xunhu(params, XUNHU_APPSECRET).lower()
    return hmac.compare_digest(expected, received.strip().lower())


async def create_payment_url(order_no: str, title: str, amount_fen: int,
                             provider: str = None) -> dict:
    """生成收银台跳转链接。provider 缺省用当前配置 PAYMENT_PROVIDER；
    resume 等续付通道必须显式传订单建单 provider 并先做一致性校验（H1）。"""
    provider = (provider or PAYMENT_PROVIDER or "").strip().lower()
    money_yuan = f"{amount_fen / 100:.2f}"

    if provider == "mock":
        if not mock_payments_allowed():
            raise ValueError("mock 支付未启用：需 ALLOW_MOCK_PAYMENTS=true 且 PUBLIC_BASE_URL 指向本机")
        return {
            "provider": "mock",
            "pay_url": f"/api/pay/mock_checkout?order_no={order_no}",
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
