"""
独立会员分级、悬浮球接口与支付回调服务 (Billing Service v2)
"""

import asyncio
import csv
import hashlib
import json
import hmac
import logging
import threading
import io
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from html import escape as html_escape
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import parse_qs, quote, urlparse

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from .auth_utils import (
    IDENTITY_HEADER,
    resolve_authenticated_user,
    verify_internal_identity,
    verify_internal_identity_claims,
)
from . import config as cfg
from .config import (
    ADMIN_API_KEY,
    EPAY_PID,
    INTERNAL_API_SECRET,
    ORDER_TTL_MINUTES,
    PAYMENT_CALLBACK_WINDOW_SECONDS,
    PAYMENT_PROVIDER,
    PRODUCT_SKUS,
    RATE_LIMIT_ENABLED,
    TIER_POLICIES,
    XUNHU_APPID,
    calc_charge,
    calc_weighted_tokens,
    get_tier_policy,
    is_admin_ip_allowed,
    is_model_allowed,
    mock_payments_allowed,
    price_per_million_yuan,
    validate_runtime_config,
)
from .database import (
    AdminConfigState,
    AuditLog,
    EntitlementEvent,
    InternalNonce,
    LatePaymentCase,
    PaymentOrder,
    RegistrationRecord,
    StorageUsage,
    SessionLocal,
    TokenLedger,
    UserQuota,
    engine,
    init_db,
)
from . import registration as reg
from . import admin_config as acfg
from . import storage as storage_mod
from .membership import (
    apply_tier_entitlement,
    describe_tier_status,
    ensure_utc,
    normalize_tier,
    tier_changed,
    tier_rank,
)
from .entitlements import (
    ensure_baseline_event,
    grant_events,
    has_entitlement_events,
    recompute_entitlements,
)
from .payment import (
    create_payment_url,
    verify_epay_callback,
    verify_mock_token,
    verify_xunhu_callback,
)
from .pricing import LEGACY_VERSION, current_snapshot, ensure_pricing_version
from .h3_ops import (audit_stored_uids, dead_letter_key,
                     dead_letter_state_key, dead_letter_token_value,
                     dead_letter_user_id, inc_metric,
                     is_malformed_dead_letter, load_dead_letter_state,
                     pending_dead_letters, render_metrics,
                     save_dead_letter_state, structured_log)
from .quota_engine import quota_engine
from .usage_stats import usage_stats
from .rate_limit import client_ip_from_headers, rate_limiter

def _assert_disabled_never_enabled(db: Session) -> None:
    """disabled 写死仅限从未启用真实支付的部署（第一层）：库中已有
    epay/xunhu 真实渠道订单即证明真实支付开启过，此时禁止切
    disabled 关停（会跳过双渠道密钥全查、回调只入队不履约），
    启动拒绝；关停只能走方案 A（PAYMENTS_ENABLED kill switch，
    须开启真实支付前实现）或方案 B（Caddy 封下单保留回调），
    provider 保持 epay/xunhu 不变。"""
    if cfg.PAYMENT_PROVIDER != "disabled":
        return
    exists = (db.query(PaymentOrder.order_no)
              .filter(PaymentOrder.provider.in_(("epay", "xunhu")))
              .first())
    if exists is not None:
        raise RuntimeError(
            "PAYMENT_PROVIDER=disabled 仅限从未启用真实支付的部署："
            "库中已有 epay/xunhu 真实渠道订单，禁止切 disabled 关停；"
            "请恢复 PAYMENT_PROVIDER=epay/xunhu，关停走方案 A "
            "PAYMENTS_ENABLED kill switch 或方案 B Caddy 封下单保留回调")


def on_startup():
    validate_runtime_config()
    init_db()
    with SessionLocal() as db:
        _assert_disabled_never_enabled(db)
        # 批N3：回载管理页持久化的倍率（覆盖 env 起始值）并播种价格版本；
        # 配置损坏不阻断启动，保留 env 倍率并告警（不静默宣称已生效）
        row = db.get(AdminConfigState, 1)
        if row is not None and row.version:
            try:
                state = acfg.validate_state(json.loads(row.config_json))
                snapshot = current_snapshot()
                snapshot["model_multipliers"] = dict(
                    sorted(state["model_multipliers"].items()))
                snapshot["feature_multipliers"] = dict(
                    sorted(state["feature_multipliers"].items()))
                snapshot["feature_min_tokens"] = dict(
                    sorted(state["feature_min_tokens"].items()))
                ensure_pricing_version(db, snapshot=snapshot)
                db.commit()
                acfg.apply_multipliers(state)  # commit 后才应用
            except Exception:
                db.rollback()
                logging.getLogger("billing.main").warning(
                    "admin config reload failed; keeping env multipliers")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # 使用 lifespan 而非已弃用的 @app.on_event("startup")，兼容新版 FastAPI/Starlette
    on_startup()
    yield


app = FastAPI(title="DeepTutor External Billing & Payment Service", version="2.0.0", lifespan=_lifespan)
STATIC_DIR = Path(__file__).parent / "static"
logger = logging.getLogger("billing.main")

LOW_BALANCE_THRESHOLD = cfg.MIN_BALANCE_THRESHOLD_TOKENS
ORDER_STATUS_LABELS = {
    "pending": "待支付",
    "paid": "已支付",
    "failed": "支付失败",
    "closed": "已关闭",
    "refunded": "已退款",
}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Resource-Policy": "same-origin",
}
HTML_CSP = (
    "default-src 'self'; script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def _iso_utc(value: Optional[datetime]) -> Optional[str]:
    utc_value = ensure_utc(value)
    return utc_value.isoformat() if utc_value else None


def fen_to_yuan(amount_fen) -> str:
    """分→元展示统一口径（顺带一致性改进，不对应审计编号）：Decimal 精确两位小数，已列展示路径共用。"""
    return f"{(Decimal(int(amount_fen or 0)) / Decimal(100)):.2f}"


def _mask_value(value) -> str:
    """日志/审计脱敏（审计 L-7）：trade_no 等标识只保留首尾，中间打码。"""
    text = str(value or "")
    if len(text) <= 6:
        return "***" if text else ""
    return f"{text[:3]}***{text[-3:]}"


_SENSITIVE_DETAIL_RE = re.compile(
    r"\b(sign|hash|token|secret|key|password)=([^\s&]+)", re.IGNORECASE
)
_TRADE_NO_DETAIL_RE = re.compile(r"\b(trade_no|refund_trade_no|bound|observed)=([^\s&]+)")


def _redact_detail(detail: str) -> str:
    """审计 detail 落库前脱敏（L-7）：签名/密钥类值全打码，流水号只留首尾。"""
    text = _SENSITIVE_DETAIL_RE.sub(lambda m: f"{m.group(1)}=***", detail or "")
    return _TRADE_NO_DETAIL_RE.sub(
        lambda m: f"{m.group(1)}={_mask_value(m.group(2))}", text
    )


def _client_ip(request: Request) -> str:
    """真实 IP：仅受信代理链解析 XFF（批H2），审计/限速/管理口共用。"""
    return client_ip_from_headers(
        {k.lower(): v for k, v in request.headers.items()},
        request.client.host if request.client else "",
        trusted_proxy_cidrs=cfg.TRUSTED_PROXY_CIDRS,
    )


def record_audit(
    db: Session,
    request: Optional[Request],
    actor: str,
    action: str,
    target: str = "",
    detail: str = "",
    ip: Optional[str] = None,
) -> None:
    """追加审计日志（不提交事务；不记录任何密钥/Token 值）。"""
    resolved_ip = ip if ip is not None else (_client_ip(request) if request is not None else "")
    db.add(
        AuditLog(
            actor=(actor or "unknown")[:64],
            action=(action or "unknown")[:64],
            target=(target or "")[:128] or None,
            detail=_redact_detail(detail or "")[:1000] or None,
            ip=(resolved_ip or "")[:64] or None,
        )
    )


# notify 未验签拒绝审计采样：notify 公网可达且隧道后源 IP 恒定，
# 伪造回调可刷爆 audit_logs。每 (provider, reason) 每 60 秒最多落
# 10 条，超出只计数不落库，下一条落库时 detail 带 suppressed=N
# 汇总被抑制条数（不静默丢弃证据）。已验签路径审计不采样。
_CALLBACK_REJECT_AUDIT_LIMIT = 10
_CALLBACK_REJECT_AUDIT_WINDOW = 60.0
_callback_reject_audit_state: dict = {}
_callback_reject_audit_lock = threading.Lock()


def _record_callback_rejected_audit(db: Session, request: Optional[Request],
                                    provider: str, target: str,
                                    reason: str, extra: str = "") -> bool:
    """采样落库 notify 拒绝审计；返回是否落库。调用方负责 commit。"""
    key = (provider, reason)
    now = time.monotonic()
    suppressed = 0
    with _callback_reject_audit_lock:
        window_start, count, pending_suppressed = \
            _callback_reject_audit_state.get(key, (now, 0, 0))
        if now - window_start >= _CALLBACK_REJECT_AUDIT_WINDOW:
            window_start, count = now, 0
            suppressed, pending_suppressed = pending_suppressed, 0
        if count >= _CALLBACK_REJECT_AUDIT_LIMIT:
            _callback_reject_audit_state[key] = (
                window_start, count, pending_suppressed + 1)
            return False
        _callback_reject_audit_state[key] = (window_start, count + 1, 0)
    detail = f"reason={reason} provider={provider}"
    if extra:
        detail += f" {extra}"
    if suppressed:
        detail += f" suppressed={suppressed}"
    record_audit(db, request, actor=f"gateway:{provider}",
                 action="pay.callback_rejected", target=target, detail=detail)
    return True


def apply_security_headers(response: Response, path: str, scheme: str = "http") -> Response:
    """统一安全响应头、缓存策略与页面 CSP。"""
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if (scheme or "").lower() == "https":
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    if path.startswith("/api/") or path in ("/vip", "/admin/usage", "/admin/config"):
        response.headers.setdefault("Cache-Control", "no-store")
    elif path in ("/vip/widget.js", "/vip/vip.js", "/vip/vip.css",
                  "/admin/usage.js", "/admin/config.js"):
        response.headers.setdefault("Cache-Control", "no-cache")
    content_type = response.headers.get("content-type", "")
    if content_type.startswith("text/html"):
        response.headers.setdefault("Content-Security-Policy", HTML_CSP)
    return response


@app.middleware("http")
async def http_guard(request: Request, call_next):
    path = request.url.path
    ip = _client_ip(request)
    if RATE_LIMIT_ENABLED:
        allowed, retry_after, _group = rate_limiter.check_request(request.method, path, ip)
        if not allowed:
            headers = {"Retry-After": str(retry_after)}
            if path.startswith("/api/pay/notify/"):
                response = PlainTextResponse("fail", status_code=429, headers=headers)
            else:
                response = JSONResponse(
                    status_code=429,
                    content={"detail": "请求过于频繁，请稍后再试"},
                    headers=headers,
                )
            return apply_security_headers(response, path, request.url.scheme)
    response = await call_next(request)
    inc_metric("http_requests_total")
    if response.status_code >= 500:
        inc_metric("http_5xx_total")
    structured_log("http", method=request.method, path=path,
                   status=response.status_code)
    return apply_security_headers(
        response,
        path,
        request.headers.get("x-forwarded-proto") or request.url.scheme,
    )


def _order_is_expired(order: PaymentOrder, now: Optional[datetime] = None) -> bool:
    if order.status != "pending":
        return False
    exp = ensure_utc(order.expire_at)
    if exp is None:
        return False
    return exp <= (ensure_utc(now) or datetime.now(timezone.utc))


def close_expired_orders(db: Session, user_id: Optional[str] = None,
                         now: Optional[datetime] = None) -> int:
    """把已过期仍处于 pending 的订单原子置为 closed，返回关闭数量。"""
    current = ensure_utc(now) or datetime.now(timezone.utc)
    conditions = [
        PaymentOrder.status == "pending",
        PaymentOrder.expire_at.isnot(None),
        PaymentOrder.expire_at <= current,
    ]
    if user_id:
        conditions.append(PaymentOrder.user_id == user_id)
    result = db.execute(
        update(PaymentOrder)
        .where(*conditions)
        .values(status="closed", closed_at=current, idempotency_key=None)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return int(result.rowcount or 0)


def serialize_order(order: PaymentOrder) -> dict:
    return {
        "order_no": order.order_no,
        "user_id": order.user_id,
        "sku_id": order.sku_id,
        "title": order.title,
        "amount_fen": order.amount_fen,
        "amount_yuan": fen_to_yuan(order.amount_fen),
        "provider": order.provider,
        "status": order.status,
        "status_label": ORDER_STATUS_LABELS.get(order.status, order.status),
        "trade_no": order.trade_no,
        "created_at": _iso_utc(order.created_at),
        "paid_at": _iso_utc(order.paid_at),
        "expire_at": _iso_utc(order.expire_at),
        "closed_at": _iso_utc(order.closed_at),
        "refunded_at": _iso_utc(order.refunded_at),
        "refund_reason": order.refund_reason,
        "pricing_version": order.pricing_version,
        "grant_tokens": order.grant_tokens,
        "snapshot_tier": order.snapshot_tier,
        "snapshot_tier_days": order.snapshot_tier_days,
        "paid_amount_fen": order.paid_amount_fen,
        "callback_count": order.callback_count or 0,
        "last_callback_at": _iso_utc(order.last_callback_at),
        "late_payment_status": order.late_payment_status or "none",
        "refund_amount_fen": order.refund_amount_fen,
        "refund_trade_no": order.refund_trade_no,
    }


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.get("/health")
def health():
    """容器健康检查：校验数据库与 Redis 连通性，不返回任何敏感信息。"""
    db_ok = True
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    redis_ok = True
    try:
        redis_ok = bool(quota_engine.ping())
    except Exception:
        redis_ok = False
    healthy = db_ok and redis_ok
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={"status": "ok" if healthy else "error", "db": db_ok, "redis": redis_ok},
    )


def verify_internal(x_internal_secret: Optional[str] = Header(default=None)):
    if (
        not INTERNAL_API_SECRET
        or not x_internal_secret
        or not hmac.compare_digest(x_internal_secret, INTERNAL_API_SECRET)
    ):
        raise HTTPException(status_code=403, detail="Invalid internal secret")


def _audit_best_effort(action: str, target: str, detail: str, ip: str) -> None:
    """守卫拒绝审计（无请求 db 会话时独立会话写入，失败不掩盖拒绝）。"""
    try:
        db = SessionLocal()
        try:
            record_audit(db, None, actor="guard", action=action,
                         target=target, detail=detail, ip=ip)
            db.commit()
        finally:
            db.close()
    except Exception:
        logger.warning("guard audit write failed action=%s", action)


def verify_admin(request: Request, x_admin_key: Optional[str] = Header(default=None)):
    # 管理员真实 IP（审计 H-5）：以受信代理链解析的真实 IP 校验白名单，
    # 非白名单拒绝+审计；密钥错误同样拒绝（不区分原因给调用方细节）。
    real_ip = _client_ip(request)
    if (
        not ADMIN_API_KEY
        or not x_admin_key
        or not x_admin_key.isascii()
        or not hmac.compare_digest(x_admin_key, ADMIN_API_KEY)
    ):
        _audit_best_effort("admin.rejected", request.url.path,
                           "reason=invalid_admin_key", real_ip)
        raise HTTPException(status_code=403, detail="Invalid admin key")
    if not is_admin_ip_allowed(real_ip):
        _audit_best_effort("admin.rejected", request.url.path,
                           "reason=source_ip_not_allowed", real_ip)
        raise HTTPException(status_code=403, detail="Admin source not allowed")


@app.get("/metrics", dependencies=[Depends(verify_admin)])
def metrics_endpoint(db: Session = Depends(get_db)):
    """M-10 metrics（管理员鉴权）：进程计数 + 现查 gauge。"""
    gauges = {
        "late_payments_queued": db.query(LatePaymentCase)
        .filter(LatePaymentCase.status == "queued").count(),
        "orders_pending": db.query(PaymentOrder)
        .filter(PaymentOrder.status == "pending").count(),
    }
    return PlainTextResponse(render_metrics(gauges),
                             media_type="text/plain; version=0.0.4")



# ---- 内部接口防重放（批H2）：时间戳+nonce+HMAC 签名（绑定方法/路径/body）----
_internal_nonces: dict = {}
_internal_nonces_lock = threading.Lock()


def internal_request_signature(secret: str, method: str, path: str,
                               body: bytes, ts: str, nonce: str) -> str:
    msg = f"{ts}.{nonce}.{method.upper()}.{path}.".encode("ascii") + hashlib.sha256(body or b"").hexdigest().encode("ascii")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _nonce_seen_db(nonce: str, now: float, ts: float = None) -> bool:
    """批H3 nonce 多副本共享存储：DB 唯一约束为权威（多 worker/副本共用），
    内存缓存仅同进程快速拒绝；DB 不可用时降级内存并登记（单进程口径）。"""
    if _nonce_seen(nonce, now, ts=ts):
        return True
    window = max(30, int(cfg.INTERNAL_REPLAY_WINDOW_SECONDS))
    base = max(now, float(ts)) if ts is not None else now
    expires = datetime.fromtimestamp(base + window + 1, tz=timezone.utc)
    try:
        db = SessionLocal()
        try:
            db.execute(text("DELETE FROM internal_nonces WHERE expires_at <= :now"),
                       {"now": datetime.fromtimestamp(now, tz=timezone.utc)})
            db.add(InternalNonce(nonce=nonce, expires_at=expires))
            db.commit()
            return False
        except IntegrityError:
            db.rollback()
            return True
        finally:
            db.close()
    except Exception:
        logger.warning("nonce shared store unavailable, degraded to in-process cache")
        inc_metric("nonce_store_degraded_total")
        return False


def _nonce_seen(nonce: str, now: float, ts: float = None) -> bool:
    window = max(30, int(cfg.INTERNAL_REPLAY_WINDOW_SECONDS))
    with _internal_nonces_lock:
        expired = [k for k, exp in _internal_nonces.items() if exp <= now]
        for k in expired:
            del _internal_nonces[k]
        if nonce in _internal_nonces:
            return True
        # 过期须覆盖签名全部有效期：未来时间戳（ts>now，窗内合法）的
        # 最后有效时刻为 ts+window，若按 now+window 过期，nonce 会在
        # 签名仍有效时提前失效被重放。故取 max(now, ts)+window 并加
        # 1 秒边界余量。
        base = max(now, float(ts)) if ts is not None else now
        _internal_nonces[nonce] = base + window + 1
        return False


async def verify_internal_request(request: Request):
    """内部接口依赖：密钥 + 防重放签名。旧的仅密钥调用一律拒绝
    （fail-closed）；nonce DB 共享存储（批H3，多副本共用唯一约束；
    DB 不可用降级单进程内存并告警登记）。"""
    verify_internal(request.headers.get("x-internal-secret"))
    ts = (request.headers.get("x-dt-timestamp") or "").strip()
    nonce = (request.headers.get("x-dt-nonce") or "").strip()
    sig = (request.headers.get("x-dt-signature") or "").strip()
    if not ts.isdigit() or not nonce or len(nonce) > 64 or not sig:
        raise HTTPException(status_code=403, detail="Missing internal replay signature")
    if not (ts + nonce + sig).isascii():
        raise HTTPException(status_code=403, detail="Invalid internal replay signature")
    now = time.time()
    if abs(now - int(ts)) > max(30, int(cfg.INTERNAL_REPLAY_WINDOW_SECONDS)):
        raise HTTPException(status_code=403, detail="Internal request timestamp out of window")
    body = await request.body()
    expected = internal_request_signature(
        INTERNAL_API_SECRET, request.method, request.url.path, body, ts, nonce)
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=403, detail="Invalid internal replay signature")
    if await asyncio.to_thread(_nonce_seen_db, nonce, now, int(ts)):
        raise HTTPException(status_code=403, detail="Internal request replay detected")


def _ensure_mock_allowed():
    if not mock_payments_allowed():
        raise HTTPException(status_code=404, detail="Not Found")


def validate_callback_order(
    db: Session,
    order_no: str,
    provider: str,
    amount_value=None,
    merchant_id=None,
    expected_merchant_id=None,
) -> bool:
    """支付回调要素绑定校验（保留兼容；通道入口已改走 handle_payment_callback）。

    - 订单必须存在，且 order.provider 与当前回调通道一致
    - 金额（元）必须与订单 amount_fen 完全一致（Decimal 精确比较）
    - 商户号（pid/appid）必须与当前配置一致
    """
    order_no = (order_no or "").strip()
    if not order_no:
        return False
    order = db.query(PaymentOrder).filter(PaymentOrder.order_no == order_no).first()
    if not order:
        return False
    if order.provider != provider:
        return False
    if expected_merchant_id is not None:
        if not str(expected_merchant_id).strip():
            return False
        if str(merchant_id or "").strip() != str(expected_merchant_id).strip():
            return False
    if amount_value is not None:
        if _parse_amount_fen(amount_value) != int(order.amount_fen):
            return False
    if order.status == "pending":
        if _order_is_expired(order):
            db.execute(
                update(PaymentOrder)
                .where(PaymentOrder.order_no == order.order_no, PaymentOrder.status == "pending")
                .values(status="closed", closed_at=datetime.now(timezone.utc), idempotency_key=None)
                .execution_options(synchronize_session=False)
            )
            db.commit()
            return False
    elif order.status != "paid":
        # closed / failed / refunded 均不可再支付
        return False
    return True


def require_signed_identity(request: Request, user_id: str) -> str:
    """内部接口必须携带与 user_id 一致的服务间签名身份令牌。"""
    return require_signed_identity_claims(request, user_id)[0]


def require_signed_identity_claims(request: Request, user_id: str):
    """返回 (uid, signed_feature)：功能标签以签名头为准（批2 防伪），
    body feature 仅作一致性校验/旧调用方兜底。"""
    signed = request.headers.get(IDENTITY_HEADER)
    if not signed:
        raise HTTPException(status_code=403, detail="Missing internal identity token")
    identity_uid, feature = verify_internal_identity_claims(signed)
    if not identity_uid or identity_uid != user_id:
        raise HTTPException(status_code=403, detail="Invalid internal identity")
    return identity_uid, feature


def resolve_feature(signed_feature: str, body_feature) -> str:
    """功能口径（批2）：签名标签优先；body 与签名不一致拒绝（防伪）；
    两者皆缺按 chat 登记；未登记功能 fail-closed（400）。"""
    body = (body_feature or "").strip().lower() if isinstance(body_feature, str) else ""
    if signed_feature and body and signed_feature != body:
        raise HTTPException(status_code=400, detail="功能标签与签名不一致")
    feat = signed_feature or body or "chat"
    if feat not in cfg.FEATURE_MULTIPLIERS:
        raise HTTPException(status_code=400, detail=f"未登记功能标签: {feat}")
    return feat


def _lock_user_row(db: Session, user_id: str):
    """批H3 行锁：PG SELECT ... FOR UPDATE 串行化同用户写路径；
    SQLite 无行锁，靠 WAL+busy_timeout 写锁与 CAS 条件更新兜底。"""
    q = db.query(UserQuota).filter(UserQuota.user_id == user_id)
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        q = q.with_for_update()
    return q.first()


def get_or_create_user(db: Session, user_id: str) -> UserQuota:
    user = _lock_user_row(db, user_id)
    if not user:
        user = UserQuota(
            user_id=user_id,
            tier="free",
            # 注册赠送 env 可关（SIGNUP_BONUS_TOKENS=0，读 cfg 现值）；
            # TierPolicy.signup_bonus_tokens 仅为目录口径默认值说明
            # 批N1：注册开启时赠送只走邮箱验证后 ledger 入账，建档不预发防双发
            token_balance=0 if cfg.REGISTRATION_ENABLED else cfg.SIGNUP_BONUS_TOKENS,
            total_used_tokens=0,
        )
        db.add(user)
        try:
            db.commit()
            db.refresh(user)
        except IntegrityError:
            # 并发首请求同时建档：回滚后读取已存在的记录
            db.rollback()
            user = db.query(UserQuota).filter(UserQuota.user_id == user_id).first()
            if not user:
                raise
    else:
        if has_entitlement_events(db, user.user_id):
            # 有权益账本：按事件重放投影当前等级（含排队权益到期接续）。
            # 批H3 读路径并发：转移事件 source_key 唯一，并发重算撞约束时
            # 回滚重读（另一请求已落转移），不向读路径抛错。
            for _attempt in range(3):
                try:
                    recompute_entitlements(db, user)
                    if db.dirty or db.new:
                        db.commit()
                    break
                except IntegrityError:
                    db.rollback()
                    user = _lock_user_row(db, user_id) or user
            # 批N1：赠送过期分账回收（lazy）；回收 0 时事件状态亦变更，须提交
            reg.expire_signup_bonuses(db, user)
            if db.dirty or db.new:
                db.commit()
        else:
            reg.expire_signup_bonuses(db, user)
            if db.dirty or db.new:
                db.commit()
            # 到期/缺到期时间的付费等级统一归一为 free（查询/读写路径一致投影）
            normalized_tier, normalized_exp = normalize_tier(user.tier, user.tier_expires_at)
            if tier_changed(user.tier, user.tier_expires_at, normalized_tier, normalized_exp):
                user.tier = normalized_tier
                user.tier_expires_at = normalized_exp
                db.commit()
    return user


def apply_grant_with_debt_offset(
    db: Session, user: UserQuota, grant_tokens: int,
    order_no: Optional[str] = None, source: str = "grant",
) -> tuple:
    """发放额度先抵扣 debt_tokens 再入余额（审计 H-2）。

    返回 (debt_offset, net_grant)。抵扣写账本 debt_offset 行
    （weighted_tokens 为负的抵扣量，与余额实际入账 net 对账：
    grant = offset + net）；不提交事务，由调用方统一 commit。
    """
    grant = max(0, int(grant_tokens or 0))
    # 批H3 欠账并发 CAS：以读到的 debt_tokens 为期望值条件更新，
    # 并发抵扣/记账改动 debt 时 rowcount=0 重读重试，防双抵扣/丢记账
    offset = net = 0
    for _attempt in range(5):
        db.refresh(user)
        debt_before = max(0, int(user.debt_tokens or 0))
        offset = min(debt_before, grant)
        net = grant - offset
        result = db.execute(
            update(UserQuota)
            .where(UserQuota.user_id == user.user_id,
                   UserQuota.debt_tokens == debt_before)
            .values(
                token_balance=case(
                    (UserQuota.token_balance >= 0, UserQuota.token_balance + net),
                    else_=net,
                ),
                debt_tokens=debt_before - offset,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 1:
            break
    else:
        raise RuntimeError("debt offset CAS contention, retry later")
    if offset > 0:
        db.add(TokenLedger(
            user_id=user.user_id, model="debt_offset",
            prompt_tokens=0, completion_tokens=0,
            total_tokens=-offset, weighted_tokens=-offset,
            request_id=f"debt-offset:{source}:{order_no or uuid.uuid4().hex[:12]}",
            pricing_version=None, multiplier=None,
            entry_type="debt_offset", order_no=order_no,
        ))
    return offset, net


def fulfill_order_idempotent(
    db: Session,
    order_no: str,
    trade_no: str = "",
    actor: str = "gateway",
    ip: str = "",
    paid_amount_fen: Optional[int] = None,
    allow_late: bool = False,
) -> bool:
    """幂等履约：用条件 UPDATE 原子认领订单，并发/重复回调只会发放一次。

    allow_late=True 仅供管理员人工处置迟到付款队列：允许认领 closed/failed
    且 late_payment_status=queued 的订单，按建单快照履约。
    """
    order = db.query(PaymentOrder).filter(PaymentOrder.order_no == order_no).first()
    if not order:
        return False
    if order.status == "paid":
        return True  # 已履约，直接幂等返回
    if allow_late:
        if not (order.status in ("pending", "closed", "failed")
                and (order.late_payment_status or "none") == "queued"):
            return False
    elif order.status != "pending":
        return False
    if not allow_late and _order_is_expired(order):
        db.execute(
            update(PaymentOrder)
            .where(PaymentOrder.order_no == order_no, PaymentOrder.status == "pending")
            .values(status="closed", closed_at=datetime.now(timezone.utc),
                    idempotency_key=None)
            .execution_options(synchronize_session=False)
        )
        db.commit()
        return False

    # 履约以建单快照为准；无快照的历史订单（legacy）才回退当前 config，且不伪造快照
    if order.grant_tokens is not None:
        grant_tokens = int(order.grant_tokens)
        snap_tier, snap_days = order.snapshot_tier, int(order.snapshot_tier_days or 0)
    else:
        sku = PRODUCT_SKUS.get(order.sku_id)
        if not sku:
            order.status = "failed"
            db.commit()
            return False
        grant_tokens, snap_tier, snap_days = sku.grant_tokens, sku.upgrade_tier, sku.tier_days

    user = get_or_create_user(db, order.user_id)
    now = datetime.now(timezone.utc)

    # 原子认领：只有把 pending 成功改成 paid 的那次回调才执行发卡
    claim_where = [PaymentOrder.order_no == order_no]
    if allow_late:
        claim_where += [
            PaymentOrder.status.in_(("pending", "closed", "failed")),
            PaymentOrder.late_payment_status == "queued",
        ]
    else:
        claim_where.append(PaymentOrder.status == "pending")
    claim_values = {
        "status": "paid",
        "trade_no": trade_no or order.trade_no,
        "paid_at": now,
    }
    if paid_amount_fen is not None:
        claim_values["paid_amount_fen"] = int(paid_amount_fen)
    if allow_late:
        claim_values["late_payment_status"] = "accepted"
    claimed = db.execute(
        update(PaymentOrder)
        .where(*claim_where)
        .values(**claim_values)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        current = db.query(PaymentOrder).filter(PaymentOrder.order_no == order_no).first()
        return bool(current and current.status == "paid")

    try:
        # 1. 发放先抵扣退款欠账 debt_tokens，剩余入余额（H-2）
        debt_offset, net_grant = apply_grant_with_debt_offset(
            db, user, grant_tokens, order_no=order_no, source="fulfill"
        )

        # 2. 权益账本：写发放事件后按事件重放重算等级
        #    （续费顺延、升级保留剩余、低等级购买排队接续；加油包只记 token 发放事件）
        ensure_baseline_event(db, user, now)
        current_tier, _ = normalize_tier(user.tier, user.tier_expires_at, now)
        deferred = bool(
            snap_tier and snap_days > 0 and tier_rank(snap_tier) < tier_rank(current_tier)
        )
        db.add(
            EntitlementEvent(
                user_id=user.user_id,
                order_no=order_no,
                event_type="deferred" if deferred else "grant",
                tier=snap_tier,
                tier_days=snap_days,
                grant_tokens=grant_tokens,
                pricing_version=order.pricing_version or LEGACY_VERSION,
                status="queued" if deferred else "active",
                source_key=f"order:{order_no}",
                detail=f"sku={order.sku_id}",
                created_at=now,
            )
        )
        db.flush()
        recompute_entitlements(db, user, now)
        record_audit(
            db,
            None,
            actor=actor,
            action="order.paid",
            target=order_no,
            detail=(
                f"user={order.user_id} sku={order.sku_id} "
                f"amount_fen={order.amount_fen} grant_tokens={grant_tokens} "
                f"debt_offset={debt_offset} net_grant={net_grant} "
                f"trade_no={trade_no or ''}"
            ),
            ip=ip,
        )
        db.commit()
    except Exception:
        # 回滚后订单回到 pending，网关重试可再次履约
        db.rollback()
        return False
    return True



LATE_PAYMENT_SLA_HOURS = 24


_AMOUNT_RE = re.compile(r"^(0|[1-9][0-9]{0,9})(\.[0-9]{1,2})?$")


def _parse_amount_fen(amount_value) -> Optional[int]:
    """回调金额（元）→ 分，格式/类型强制（批H2）：仅接受 ASCII 十进制
    字符串（整数部无前导零/符号/指数/千分位，小数至多 2 位）或 int 元；
    float/bool/非 ASCII 数字/超长一律拒绝。Decimal 精确换算。"""
    if amount_value is None or isinstance(amount_value, bool):
        return None
    if isinstance(amount_value, int):
        return amount_value * 100 if 0 <= amount_value <= 9999999999 else None
    if not isinstance(amount_value, str):
        return None
    text = amount_value.strip()
    if not text.isascii() or not _AMOUNT_RE.match(text):
        return None
    try:
        yuan = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not yuan.is_finite():
        return None
    return int(yuan * 100)


_CALLBACK_TS_FIELDS = ("timestamp", "notify_time", "pay_time", "time", "ts")


def callback_timestamp_within_window(params: dict, now_ts: Optional[float] = None) -> bool:
    """回调签名时间窗（审计 M-6）：参数带 timestamp 类字段时校验偏差
    不超过 PAYMENT_CALLBACK_WINDOW_SECONDS，超窗视为旧签名重放拒绝；
    渠道未携带时间字段时放行（签名+trade_no 唯一+paid 幂等防重放）。
    时间字段支持 epoch 秒/毫秒与常见日期时间字符串；无时区字符串按
    Asia/Shanghai 解析（国内渠道回调时间多为北京时间，按 UTC 解析会偏
    8 小时导致超窗全量拒绝），带时区按其时区解析。"""
    raw = None
    for field in _CALLBACK_TS_FIELDS:
        if params.get(field) not in (None, ""):
            raw = str(params[field]).strip()
            break
    if raw is None:
        return True
    ts = None
    try:
        value = float(raw)
        ts = value / 1000.0 if value > 1e11 else value
    except ValueError:
        # 带时区 ISO 字符串（如 2026-12-25T12:00:00+08:00）按其时区解析
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                ts = parsed.timestamp()
        except ValueError:
            ts = None
        if ts is None:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S",
                        "%Y-%m-%dT%H:%M:%S"):
                try:
                    ts = datetime.strptime(raw[:19], fmt).replace(
                        tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
                    break
                except ValueError:
                    continue
    if ts is None:
        return False
    current = time.time() if now_ts is None else now_ts
    return abs(current - ts) <= PAYMENT_CALLBACK_WINDOW_SECONDS


def handle_payment_callback(
    db: Session,
    provider: str,
    order_no: str,
    trade_no: str = "",
    amount_value=None,
    merchant_id=None,
    expected_merchant_id=None,
    ip: str = "",
    queue_only: bool = False,
) -> tuple:
    """H1 支付成功回调统一处理（签名/成功状态已在通道入口校验）。

    返回 (acknowledge, outcome)：acknowledge=True 表示回网关 success
    （已履约、幂等重放、或迟到付款已入异常队列停止重试）。
    校验顺序：订单存在 → 通道与建单 provider 一致 → 商户号 → 金额与
    建单快照 amount_fen 一致 → trade_no 未绑定其他订单 → 状态分流
    （paid 幂等 / pending 未过期履约 / 过期·closed·failed 入迟到队列 /
    refunded 回 success 止重试，审计 L-3）。每次到达的成功回调都递增 callback_count 并记
    last_callback_at；拒绝与入队均审计。
    queue_only=True（PAYMENT_PROVIDER=disabled 关停期）：已验签回调
    不得一刀切拒绝——pending 未过期也不自动履约，关闭订单后入迟到
    队列人工处置并回 success 止重试，保留已支付事实待对账。
    """
    now = datetime.now(timezone.utc)
    order_no = (order_no or "").strip()
    trade_no = (trade_no or "").strip()
    actor = f"gateway:{provider}"
    order = (
        db.query(PaymentOrder).filter(PaymentOrder.order_no == order_no).first()
        if order_no else None
    )
    if not order:
        record_audit(db, None, actor=actor, action="pay.callback_rejected",
                     target=order_no[:128], detail=f"reason=unknown_order provider={provider}",
                     ip=ip)
        db.commit()
        return False, "unknown_order"

    # 回调计数真实递增（原子 UPDATE，避免并发丢计数）
    db.execute(
        update(PaymentOrder)
        .where(PaymentOrder.order_no == order_no)
        .values(
            callback_count=case(
                (PaymentOrder.callback_count.is_(None), 1),
                else_=PaymentOrder.callback_count + 1,
            ),
            last_callback_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    db.refresh(order)

    def reject(reason: str, detail: str = ""):
        record_audit(db, None, actor=actor, action="pay.callback_rejected",
                     target=order_no,
                     detail=f"reason={reason} provider={provider} {detail}".strip()[:1000],
                     ip=ip)
        db.commit()
        return False, reason

    if order.provider != provider:
        return reject("provider_mismatch", f"order_provider={order.provider}")
    if expected_merchant_id is not None:
        if not str(expected_merchant_id).strip() or \
                str(merchant_id or "").strip() != str(expected_merchant_id).strip():
            return reject("merchant_mismatch")
    # 真实渠道回调必须带金额与流水号，缺失拒绝+审计（mock 本地通道
    # 无金额字段，金额以订单快照为准，流水号由入口合成）
    if provider != "mock" and (amount_value is None or str(amount_value).strip() == ""):
        return reject("missing_amount")
    if not trade_no:
        return reject("missing_trade_no")
    paid_fen = None
    if amount_value is not None:
        paid_fen = _parse_amount_fen(amount_value)
        if paid_fen is None or paid_fen != int(order.amount_fen):
            return reject(
                "amount_mismatch",
                f"expected_fen={order.amount_fen} observed={str(amount_value)[:32]}",
            )
    else:
        paid_fen = int(order.amount_fen)
    if trade_no:
        conflict = (
            db.query(PaymentOrder)
            .filter(PaymentOrder.trade_no == trade_no,
                    PaymentOrder.order_no != order_no)
            .first()
        )
        if conflict:
            return reject("trade_no_conflict",
                          f"trade_no={trade_no[:80]} bound_order={conflict.order_no}")
        if order.trade_no and order.trade_no != trade_no and order.status == "paid":
            return reject("trade_no_mismatch",
                          f"bound={order.trade_no[:80]} observed={trade_no[:80]}")

    if order.status == "paid":
        return True, "already_paid"
    if order.status == "refunded":
        # 审计 L-3：已退款订单收到成功回调回 success 止网关重试
        # （回 fail 会无限重试），不重复发放，审计留痕
        record_audit(db, None, actor=actor,
                     action="pay.callback_after_refund",
                     target=order_no,
                     detail=f"provider={provider} trade_no={trade_no[:80]}",
                     ip=ip)
        db.commit()
        return True, "already_refunded"

    expired = _order_is_expired(order, now)
    if order.status == "pending" and not expired and not queue_only:
        ok = fulfill_order_idempotent(
            db, order_no, trade_no=trade_no, actor=actor, ip=ip,
            paid_amount_fen=paid_fen,
        )
        return (True, "fulfilled") if ok else reject("fulfill_failed")

    # 迟到/关停期付款：pending 已过期 / closed / failed，或 disabled
    # queue_only 下 pending 未过期收到已验签成功回调。不自动履约、
    # 不自动退款，进异常队列人工处置（目标 24 小时内）。
    if order.status == "pending":  # 已过期或关停期，先关闭防续付双付
        db.execute(
            update(PaymentOrder)
            .where(PaymentOrder.order_no == order_no, PaymentOrder.status == "pending")
            .values(status="closed", closed_at=now, idempotency_key=None)
            .execution_options(synchronize_session=False)
        )
        db.commit()
        db.refresh(order)
    case_row = (
        db.query(LatePaymentCase).filter(LatePaymentCase.order_no == order_no).first()
    )
    if case_row and case_row.status != "queued":
        # 已人工处置后又收到回调：幂等确认，避免网关无限重试，审计留痕
        record_audit(db, None, actor=actor, action="pay.late_callback_after_resolve",
                     target=order_no,
                     detail=f"case_status={case_row.status} trade_no={trade_no[:80]}", ip=ip)
        db.commit()
        return True, "late_already_resolved"
    if case_row and case_row.trade_no and trade_no and case_row.trade_no != trade_no:
        # 批H3：迟到队列二次回调不同 trade_no——疑似第二笔付款，
        # 不覆盖首笔流水、不自动处置，拒绝并审计待人工核对（登记口径）
        record_audit(db, None, actor=actor,
                     action="pay.late_second_trade_no_rejected",
                     target=order_no,
                     detail=(f"queued_trade_no={case_row.trade_no[:80]} "
                             f"observed_trade_no={trade_no[:80]} provider={provider}"),
                     ip=ip)
        db.commit()
        inc_metric("late_second_trade_no_rejected_total")
        return False, "late_second_trade_no"
    if case_row:
        case_row.callback_count = int(case_row.callback_count or 0) + 1
        case_row.updated_at = now
        outcome = "late_queued_duplicate"
    else:
        db.add(LatePaymentCase(
            order_no=order_no, user_id=order.user_id, provider=provider,
            trade_no=trade_no or None, paid_amount_fen=paid_fen,
            status="queued", callback_count=1, created_at=now, updated_at=now,
        ))
        outcome = "disabled_queued" if queue_only else "late_queued"
    db.execute(
        update(PaymentOrder)
        .where(PaymentOrder.order_no == order_no)
        .values(
            late_payment_status="queued",
            paid_amount_fen=paid_fen,
            trade_no=trade_no or order.trade_no,
        )
        .execution_options(synchronize_session=False)
    )
    record_audit(db, None, actor=actor, action="pay.late_payment_queued",
                 target=order_no,
                 detail=(f"user={order.user_id} provider={provider} "
                         f"paid_amount_fen={paid_fen} trade_no={trade_no[:80]} "
                         f"sla_hours={LATE_PAYMENT_SLA_HOURS}"
                         + (" reason=payments_disabled" if queue_only else "")),
                 ip=ip)
    try:
        db.commit()
    except IntegrityError:
        # 并发重复迟到回调撞队列唯一约束：回滚后按已入队幂等确认
        db.rollback()
        return True, "late_queued_duplicate"
    return True, outcome


# -------------------- 请求模型 --------------------

class CheckRequest(BaseModel):
    user_id: str
    model: Optional[str] = None
    feature: Optional[str] = None  # 批2 功能标签（签名头为准）
    acquire_slot: bool = False
    lease_id: Optional[str] = None
    request_id: Optional[str] = None  # 兼容别名，等同于 lease_id


class DeductRequest(BaseModel):
    user_id: str
    model: str
    prompt_tokens: int = Field(ge=0, default=0)
    completion_tokens: int = Field(ge=0, default=0)
    total_tokens: int = Field(ge=0, default=0)
    request_id: Optional[str] = None
    lease_id: Optional[str] = None
    feature: Optional[str] = None  # 批2 功能标签（签名头为准）


class ReleaseSlotRequest(BaseModel):
    user_id: str
    lease_id: Optional[str] = None
    request_id: Optional[str] = None  # 兼容别名，等同于 lease_id


class CreateOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str


class ResumeOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_no: str = Field(min_length=1, max_length=64)


class RefundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="", max_length=200)
    # H1 legacy 正式处置：legacy 订单退款必须显式 confirm_legacy=true，
    # 可手工指定核对后的回收量与等级处置（manual_tier/manual_tier_days），
    # 全部审计留痕；非 legacy 订单忽略这些字段
    confirm_legacy: bool = False
    manual_clawback_tokens: Optional[int] = Field(default=None, ge=0)
    manual_tier: Optional[str] = None
    manual_tier_days: int = Field(default=0, ge=0, le=3650)


class LatePaymentResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # fulfill=按订单快照人工履约；refund_mark=渠道已退款后标记
    action: str = Field(pattern="^(fulfill|refund_mark)$")
    note: str = Field(default="", max_length=500)
    refund_trade_no: Optional[str] = Field(default=None, max_length=128)


class SetTierRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    tier: str
    days: int = Field(default=30, ge=0, le=3650)
    # 仅显式传入时加额度，避免重复调用 set_tier 反复发放"月度额度"
    grant_tokens: int = Field(default=0, ge=0)


class TopupRequest(BaseModel):
    user_id: str
    tokens: int = Field(gt=0)


class DebtWaiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # amount_tokens 缺省/None = 豁免全部 debt；传值不得超过当前 debt
    amount_tokens: Optional[int] = Field(default=None, gt=0)
    reason: str = Field(default="", max_length=200)


# -------------------- 内部接口 --------------------

@app.post("/internal/check", dependencies=[Depends(verify_internal_request)])
def internal_check(req: CheckRequest, request: Request, db: Session = Depends(get_db)):
    _uid, signed_feature = require_signed_identity_claims(request, req.user_id)
    feature = resolve_feature(signed_feature, req.feature)  # 未登记 fail-closed
    user = get_or_create_user(db, req.user_id)
    policy = get_tier_policy(user.tier)

    if req.model and not is_model_allowed(user.tier, req.model):
        return {
            "allowed": False,
            "tier": user.tier,
            "balance": user.token_balance,
            "reason": f"当前等级 [{policy.display_name}] 不支持模型 {req.model}，请前往 /vip 升级会员",
        }

    # 最低余额门槛（敞口公式）：占槽的新额度消耗调用须余额达门槛，
    # 否则拒绝（已开始流式不受影响，非模型页不走此路径）。
    if req.acquire_slot and int(user.token_balance or 0) < cfg.MIN_BALANCE_THRESHOLD_TOKENS:
        return {"allowed": False, "tier": user.tier,
                "balance": int(user.token_balance or 0),
                "reason": "您的 Token 额度已用尽，请前往 /vip 充值或升级会员"}
    lease_id = req.lease_id or req.request_id
    allowed, bal, code, granted_lease = quota_engine.check(
        user_id=user.user_id,
        db_balance=int(user.token_balance or 0),
        max_conc=policy.max_concurrency,
        acquire_slot=req.acquire_slot,
        lease_id=lease_id,
    )
    if not allowed:
        msg = (
            "您的 Token 额度已用尽，请前往 /vip 充值或升级会员"
            if code == "INSUFFICIENT_BALANCE"
            else f"并发请求已达上限 ({policy.max_concurrency})，请稍后再试"
        )
        return {"allowed": False, "tier": user.tier, "balance": bal, "reason": msg}

    result = {"allowed": True, "tier": user.tier, "balance": bal, "reason": "OK",
              "feature": feature}
    if granted_lease:
        result["lease_id"] = granted_lease
    return result


@app.post("/internal/deduct", dependencies=[Depends(verify_internal_request)])
def internal_deduct(req: DeductRequest, request: Request, db: Session = Depends(get_db)):
    _uid, signed_feature = require_signed_identity_claims(request, req.user_id)
    feature = resolve_feature(signed_feature, req.feature)
    user = get_or_create_user(db, req.user_id)
    total = req.total_tokens or (req.prompt_tokens + req.completion_tokens)
    try:
        weighted, feature, feature_mult, min_hit = calc_charge(req.model, total, feature)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # 扣费幂等：同一 (user_id, request_id) 只入账一次，重复回调返回首次结果
    if req.request_id:
        existing = (
            db.query(TokenLedger)
            .filter(TokenLedger.user_id == user.user_id, TokenLedger.request_id == req.request_id)
            .first()
        )
        if existing:
            if req.lease_id:
                quota_engine.release_lease(user.user_id, req.lease_id)
            return {
                "ok": True,
                "idempotent": True,
                "weighted_deducted": existing.weighted_tokens,
                "remaining_balance": int(user.token_balance),
            }

    pricing = ensure_pricing_version(db)
    multiplier_snapshot = cfg.MODEL_MULTIPLIERS.get(req.model)
    try:
        # 余额唯一真相源为数据库：原子扣减并钳制下限为 0，绝不整值回写覆盖并发更新
        db.execute(
            update(UserQuota)
            .where(UserQuota.user_id == user.user_id)
            .values(
                token_balance=case(
                    (UserQuota.token_balance >= weighted, UserQuota.token_balance - weighted),
                    else_=0,
                ),
                total_used_tokens=UserQuota.total_used_tokens + weighted,
            )
            .execution_options(synchronize_session=False)
        )
        db.add(
            TokenLedger(
                user_id=user.user_id,
                model=req.model,
                prompt_tokens=req.prompt_tokens,
                completion_tokens=req.completion_tokens,
                total_tokens=total,
                weighted_tokens=weighted,
                request_id=req.request_id,
                pricing_version=pricing.version,
                multiplier=multiplier_snapshot,
                feature=feature,
                feature_multiplier=feature_mult,
                min_charge_applied=min_hit,
                entry_type="usage",
            )
        )
        db.commit()
    except IntegrityError:
        # 并发重复扣费：唯一索引冲突时回滚本次扣减与流水，返回幂等结果
        db.rollback()
        existing = None
        if req.request_id:
            existing = (
                db.query(TokenLedger)
                .filter(TokenLedger.user_id == req.user_id, TokenLedger.request_id == req.request_id)
                .first()
            )
        if not existing:
            raise
        fresh = db.query(UserQuota).filter(UserQuota.user_id == req.user_id).first()
        if req.lease_id:
            quota_engine.release_lease(user.user_id, req.lease_id)
        return {
            "ok": True,
            "idempotent": True,
            "weighted_deducted": existing.weighted_tokens,
            "remaining_balance": int(fresh.token_balance if fresh else 0),
        }

    db.refresh(user)
    if req.lease_id:
        quota_engine.release_lease(user.user_id, req.lease_id)

    return {"ok": True, "weighted_deducted": weighted,
            "remaining_balance": int(user.token_balance), "feature": feature,
            "feature_multiplier": feature_mult, "min_charge_applied": min_hit}


@app.post("/internal/release_slot", dependencies=[Depends(verify_internal_request)])
def internal_release_slot(req: ReleaseSlotRequest, request: Request):
    require_signed_identity(request, req.user_id)
    lease_id = req.lease_id or req.request_id
    released = quota_engine.release_lease(req.user_id, lease_id) if lease_id else False
    return {"ok": True, "released": released}


@app.post("/internal/refresh_slot", dependencies=[Depends(verify_internal_request)])
def internal_refresh_slot(req: ReleaseSlotRequest, request: Request):
    require_signed_identity(request, req.user_id)
    lease_id = req.lease_id or req.request_id
    refreshed = quota_engine.refresh_lease(req.user_id, lease_id) if lease_id else False
    return {"ok": True, "refreshed": refreshed}


class StorageCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    incoming_bytes: int = Field(default=0, ge=0)
    incoming_files: int = Field(default=1, ge=0)


class StorageReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    used_bytes: int = Field(ge=0)
    file_count: int = Field(default=0, ge=0)


@app.post("/internal/storage/check", dependencies=[Depends(verify_internal_request)])
def internal_storage_check(req: StorageCheckRequest, request: Request,
                           db: Session = Depends(get_db)):
    """批N2 写前预检（overlay 守卫调用，签名身份）：超限冻结/磁盘
    总闸/embedding 预估任一不满足即拒绝新增；不删任何存量数据。"""
    require_signed_identity(request, req.user_id)
    user = get_or_create_user(db, req.user_id)
    result = storage_mod.evaluate(db, user, req.incoming_bytes, req.incoming_files)
    if not result["allowed"]:
        record_audit(db, request, user.user_id, "storage.rejected", user.user_id,
                     f"code={result['code']} used={result['used_bytes']} "
                     f"quota={result['quota_bytes']} incoming={req.incoming_bytes}")
        db.commit()
    return result


@app.get("/api/vip/storage")
def get_my_storage(request: Request, db: Session = Depends(get_db)):
    """本人存储用量/配额/冻结状态（用户可见口径：目录实际占用含索引）。"""
    resolved_uid = resolve_authenticated_user(request)
    if not resolved_uid:
        return {"authenticated": False, "detail": "未检测到有效的 DeepTutor 登录态"}
    user = get_or_create_user(db, resolved_uid)
    result = storage_mod.evaluate(db, user, incoming_bytes=0, incoming_files=0)
    result.pop("allowed", None)
    result.pop("reason", None)
    result.pop("code", None)
    return {"authenticated": True, "user_id": user.user_id, **result}


@app.get("/api/admin/storage", dependencies=[Depends(verify_admin)])
def admin_storage(request: Request, db: Session = Depends(get_db)):
    """管理员存储总览：磁盘总闸 + 超限用户（冻结中，宽限保留不删）。"""
    rows = (db.query(StorageUsage)
            .filter(StorageUsage.over_since.isnot(None))
            .order_by(StorageUsage.used_bytes.desc()).limit(200).all())
    return {
        "disk": storage_mod.disk_gate_state(),
        "quota_mb": cfg.STORAGE_QUOTA_MB,
        "grace_days": cfg.STORAGE_GRACE_DAYS,
        "over_quota_users": [
            {"user_id": r.user_id, "used_bytes": int(r.used_bytes or 0),
             "file_count": int(r.file_count or 0), "source": r.source,
             "over_since": _iso_utc(r.over_since),
             "grace_until": _iso_utc(
                 ensure_utc(r.over_since) + timedelta(days=cfg.STORAGE_GRACE_DAYS))
             if r.over_since else None}
            for r in rows],
    }


@app.post("/api/admin/storage/scan", dependencies=[Depends(verify_admin)])
def admin_storage_scan(request: Request, db: Session = Depends(get_db)):
    """管理员触发全量扫描核算（扫描根下每个用户目录），审计留痕。"""
    root = cfg.STORAGE_SCAN_ROOT
    scanned = 0
    if root and Path(root).is_dir():
        for entry in sorted(Path(root).iterdir()):
            if entry.is_dir() and not entry.is_symlink():
                user = get_or_create_user(db, entry.name)
                storage_mod.refresh_usage(db, user.user_id, user.tier)
                scanned += 1
    record_audit(db, request, "admin", "storage.scan", root or "",
                 f"users={scanned}")
    db.commit()
    return {"ok": True, "scanned_users": scanned,
            "disk": storage_mod.disk_gate_state()}


@app.post("/api/admin/storage/report", dependencies=[Depends(verify_admin)])
def admin_storage_report(req: StorageReportRequest, request: Request,
                         db: Session = Depends(get_db)):
    """管理员上报用量（无扫描根时的核算来源），审计留痕；不删数据。"""
    user = get_or_create_user(db, req.user_id)
    row = db.query(StorageUsage).filter(
        StorageUsage.user_id == req.user_id).first()
    if row is None:
        row = StorageUsage(user_id=req.user_id)
        db.add(row)
    row.used_bytes = req.used_bytes
    row.file_count = req.file_count
    row.source = "report"
    row.scanned_at = datetime.now(timezone.utc)
    if req.used_bytes > cfg.storage_quota_bytes(user.tier):
        if row.over_since is None:
            row.over_since = datetime.now(timezone.utc)
    else:
        row.over_since = None
    record_audit(db, request, "admin", "storage.report", req.user_id,
                 f"used={req.used_bytes} files={req.file_count}")
    db.commit()
    return {"ok": True, "user_id": req.user_id,
            "over_quota": row.over_since is not None}


# -------------------- 静态页面与悬浮球脚本 --------------------


# -------------------- 批N1 自助注册（邀请制，开关默认关） --------------------

class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str
    password: str = Field(min_length=8, max_length=128)
    invite_code: str
    captcha_id: str
    captcha_answer: str


class RegistrationKillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    killed: bool
    reason: str = ""


class RegistrationBonusRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str


def _registration_unavailable(db: Session) -> Optional[str]:
    if not cfg.REGISTRATION_ENABLED:
        return "registration disabled"
    if reg.kill_switch_active(db):
        return "registration temporarily closed"
    if storage_mod.disk_gate_state()["triggered"]:
        return "disk gate: storage full"  # 批N2 磁盘总闸暂停新注册
    return None


@app.get("/api/register/captcha")
def register_captcha(db: Session = Depends(get_db)):
    if _registration_unavailable(db):
        raise HTTPException(status_code=503, detail="注册暂未开放")
    cid, svg = reg.new_captcha()
    return {"captcha_id": cid, "captcha_svg": svg}


@app.post("/api/register")
def register(req: RegisterRequest, request: Request, db: Session = Depends(get_db)):
    _require_csrf(request)
    if _registration_unavailable(db):
        raise HTTPException(status_code=503, detail="注册暂未开放")
    email = reg.normalize_email(req.email)
    if not reg.valid_email(email):
        raise HTTPException(status_code=400, detail="邮箱格式不正确")
    if not reg.captcha_ok(req.captcha_id, req.captcha_answer):
        raise HTTPException(status_code=400, detail="验证码不正确或已过期")
    if not reg.invite_code_ok(req.invite_code):
        record_audit(db, request, "register", "register.rejected", email, "bad invite code")
        db.commit()
        raise HTTPException(status_code=403, detail="邀请码不正确")
    # 同邮箱限流（IP 限流由中间件 register 组承担）
    allowed, _retry = rate_limiter.hit(f"register-email:{email}", 3, 3600)
    if not allowed:
        raise HTTPException(status_code=429, detail="该邮箱注册尝试过多，请稍后再试")
    existing = db.query(RegistrationRecord).filter(RegistrationRecord.email == email).first()
    if existing is not None:
        # 邮箱幂等：不重复建号、不重复发赠送；未验证可重发验证邮件
        if existing.status == "pending_verification":
            _send_verification(db, request, existing)
            return {"status": "pending_verification", "detail": "验证邮件已重发"}
        if existing.status in ("creating", "orphan"):
            # 上游孤儿恢复：预登记记录证明此前建号尝试，续跑绑定/重建
            return _complete_registration(db, request, existing, req.password,
                                          allow_exists_bind=True)
        raise HTTPException(status_code=409, detail="该邮箱已注册，请直接登录")
    # 异常量自动 kill switch（防刷爆赠送池/上游）
    if reg.recent_registration_count(db, hours=1) >= cfg.REGISTRATION_MAX_PER_HOUR:
        reg.set_kill_switch(db, True, "auto: hourly registration cap")
        record_audit(db, request, "register", "register.auto_killed", email,
                     f"hourly cap {cfg.REGISTRATION_MAX_PER_HOUR}")
        db.commit()
        raise HTTPException(status_code=503, detail="注册暂时关闭，请稍后再试")
    # 预登记（防上游孤儿）：先落 creating 记录再调上游建号；进程崩溃/
    # 响应丢失/落库失败时记录可追溯，凭同邮箱重试续跑绑定，不留无主账号
    record = RegistrationRecord(
        email=email, user_id=None, status="creating",
        bonus_tokens=cfg.SIGNUP_BONUS_TOKENS, ip=_client_ip(request),
    )
    db.add(record)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="该邮箱已注册，请直接登录")
    db.refresh(record)
    return _complete_registration(db, request, record, req.password,
                                  allow_exists_bind=False)


def _complete_registration(db: Session, request: Request,
                           record: RegistrationRecord, password: str,
                           allow_exists_bind: bool):
    """上游建号并绑定 uid 到预登记记录，成功转 pending_verification。

    allow_exists_bind=False（首次）：上游已存在=存量账号，记录标 failed、
    409 不发赠送防冒领。True（creating/orphan 续跑）：上游已存在视为
    此前建号成功未落 uid，按邮箱查 uid 绑定；查不到置 orphan 人工对账。
    上游不可达/5xx 结果不明：保持 creating 可重试，不标 failed。
    """
    email = record.email
    try:
        uid = reg.create_upstream_user(email, password)
    except reg.UpstreamExists:
        if not allow_exists_bind:
            record.status = "failed"
            record_audit(db, request, "register", "register.rejected", email,
                         "upstream exists")
            db.commit()
            raise HTTPException(status_code=409, detail="该邮箱已注册，请直接登录")
        try:
            uid = reg.lookup_upstream_user(email)
        except RuntimeError:
            record.status = "orphan"
            record_audit(db, request, "register", "register.upstream_orphan",
                         email, "exists but uid lookup failed")
            db.commit()
            raise HTTPException(status_code=502,
                                detail="注册服务暂不可用，请稍后再试")
    except RuntimeError:
        record.status = "creating"
        record_audit(db, request, "register", "register.upstream_failed", email, "")
        db.commit()
        raise HTTPException(status_code=502, detail="注册服务暂不可用，请稍后再试")
    record.user_id = uid
    record.status = "pending_verification"
    record_audit(db, request, "register", "register.created", email, f"uid={uid}")
    db.commit()
    _send_verification(db, request, record)
    return {"status": "pending_verification", "detail": "请查收验证邮件，验证后赠送入账"}

def _send_verification(db: Session, request: Request, record: RegistrationRecord) -> None:
    token = secrets.token_urlsafe(32)
    record.verification_token_hash = reg._hash(token)
    record.verification_expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
    db.commit()
    try:
        reg.send_verification_email(record.email, token)
    except Exception:
        record_audit(db, request, "register", "register.verify_mail_failed", record.email, "")
        db.commit()


@app.get("/api/register/verify")
def register_verify(token: str, request: Request, db: Session = Depends(get_db)):
    # kill switch/注册关闭时 verify 同步停发（限流走 register 组，见
    # rate_limit）：503 且不消费 token，解除后原链接仍可验证
    if _registration_unavailable(db):
        raise HTTPException(status_code=503, detail="注册暂未开放，请稍后再试")
    record = (
        db.query(RegistrationRecord)
        .filter(RegistrationRecord.verification_token_hash == reg._hash(token or ""))
        .first()
    )
    now = datetime.now(timezone.utc)
    if record is None or record.verification_expires_at is None or \
            ensure_utc(record.verification_expires_at) < now:
        raise HTTPException(status_code=400, detail="验证链接无效或已过期，请重新注册获取")
    if record.email_verified_at is None:
        record.email_verified_at = now
    record.verification_token_hash = None
    record.verification_expires_at = None
    try:
        granted = reg.grant_signup_bonus(db, record)
    except OperationalError:
        db.rollback()  # 池子锁竞争：token 未消费，可重试，不超发
        raise HTTPException(status_code=503, detail="系统繁忙，请稍后重试验证链接")
    if not granted:
        record.status = "bonus_pending"
    record_audit(db, request, "register", "register.verified", record.email,
                 f"bonus_granted={granted} tokens={record.bonus_tokens}")
    db.commit()
    return {
        "status": record.status,
        "bonus_tokens": record.bonus_tokens if granted else 0,
        "detail": "邮箱验证成功，赠送已入账" if granted else "邮箱验证成功，赠送待补发",
    }


@app.post("/api/admin/registration/kill", dependencies=[Depends(verify_admin)])
def admin_registration_kill(req: RegistrationKillRequest, request: Request,
                            db: Session = Depends(get_db)):
    reg.set_kill_switch(db, req.killed, req.reason)
    record_audit(db, request, "admin", "register.kill_switch", "",
                 f"killed={req.killed} reason={req.reason}")
    db.commit()
    return {"killed": req.killed}


@app.post("/api/admin/registration/bonus/retry", dependencies=[Depends(verify_admin)])
def admin_registration_bonus_retry(req: RegistrationBonusRetryRequest, request: Request,
                                   db: Session = Depends(get_db)):
    # pending 补偿禁用：注册关闭/kill switch 期间 bonus_pending 补发同步
    # 停发（紧急停发须真停），解除后管理员再补发
    if _registration_unavailable(db):
        raise HTTPException(status_code=503, detail="注册已关闭/kill switch 期间禁止赠送补发")
    email = reg.normalize_email(req.email)
    record = db.query(RegistrationRecord).filter(RegistrationRecord.email == email).first()
    if record is None or record.email_verified_at is None:
        raise HTTPException(status_code=404, detail="无已验证的注册记录")
    try:
        granted = reg.grant_signup_bonus(db, record)
    except OperationalError:
        db.rollback()
        raise HTTPException(status_code=503, detail="系统繁忙，请稍后重试补发")
    record_audit(db, request, "admin", "register.bonus_retry", email, f"granted={granted}")
    db.commit()
    return {"status": record.status, "granted": granted}


@app.get("/vip")
def vip_portal():
    return FileResponse(
        STATIC_DIR / "vip.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/vip/vip.css")
def vip_css():
    return FileResponse(STATIC_DIR / "vip.css", media_type="text/css")


@app.get("/vip/vip.js")
def vip_js():
    return FileResponse(STATIC_DIR / "vip.js", media_type="application/javascript")


@app.get("/vip/widget.js")
def vip_widget_js():
    return FileResponse(
        STATIC_DIR / "widget.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


# -------------------- 用户额度与套餐接口（自动识别原生账号） --------------------

@app.get("/api/vip/skus")
def list_skus():
    return {
        "payment_provider": PAYMENT_PROVIDER,
        "order_ttl_minutes": ORDER_TTL_MINUTES,
        "skus": [
            {
                "sku_id": s.sku_id,
                "title": s.title,
                "description": s.description,
                "price_yuan": fen_to_yuan(s.price_fen),
                "grant_tokens": s.grant_tokens,
                "unit_price_per_million_yuan": f"{price_per_million_yuan(s):.2f}",
                "upgrade_tier": s.upgrade_tier,
                "tier_days": s.tier_days,
            }
            for s in PRODUCT_SKUS.values()
        ],
    }


@app.get("/api/vip/me")
def get_my_quota(request: Request, db: Session = Depends(get_db)):
    resolved_uid = resolve_authenticated_user(request)
    if not resolved_uid:
        return {"authenticated": False, "detail": "未检测到有效的 DeepTutor 登录态"}

    user = get_or_create_user(db, resolved_uid)
    close_expired_orders(db, user_id=resolved_uid)
    policy = get_tier_policy(user.tier)
    ledgers = (
        db.query(TokenLedger)
        .filter(TokenLedger.user_id == resolved_uid)
        .order_by(TokenLedger.id.desc())
        .limit(20)
        .all()
    )
    orders = (
        db.query(PaymentOrder)
        .filter(PaymentOrder.user_id == resolved_uid)
        .order_by(PaymentOrder.created_at.desc())
        .limit(10)
        .all()
    )
    return {
        "authenticated": True,
        "user_id": user.user_id,
        "tier": user.tier,
        "tier_display": policy.display_name,
        "tier_status": describe_tier_status(user.tier, user.tier_expires_at),
        "token_balance": user.token_balance,
        "debt_tokens": int(user.debt_tokens or 0),
        "total_used_tokens": user.total_used_tokens,
        "max_concurrency": policy.max_concurrency,
        "allowed_models": policy.allowed_models,
        "tier_expires_at": _iso_utc(user.tier_expires_at),
        "low_balance_threshold": LOW_BALANCE_THRESHOLD,
        "server_time": _iso_utc(datetime.now(timezone.utc)),
        "recent_usage": [
            {
                "model": row.model,
                "prompt_tokens": row.prompt_tokens,
                "completion_tokens": row.completion_tokens,
                "weighted_tokens": row.weighted_tokens,
                "created_at": _iso_utc(row.created_at),
            }
            for row in ledgers
        ],
        "entitlements": [
            {"tier": e.tier, "status": e.status,
             "starts_at": _iso_utc(e.starts_at), "expires_at": _iso_utc(e.expires_at),
             "expired": e.status == "expired"}
            for e in db.query(EntitlementEvent)
            .filter(EntitlementEvent.user_id == resolved_uid,
                    EntitlementEvent.event_type.in_(("grant", "deferred", "baseline", "manual")))
            .order_by(EntitlementEvent.id.desc()).limit(10).all()
        ],
        "recent_orders": [
            {
                "order_no": o.order_no,
                "title": o.title,
                "amount_yuan": fen_to_yuan(o.amount_fen),
                "status": o.status,
                "status_label": ORDER_STATUS_LABELS.get(o.status, o.status),
                "created_at": _iso_utc(o.created_at),
                "expire_at": _iso_utc(o.expire_at),
                "expired": o.status == "closed" and o.expire_at is not None,
                "status_note": ("订单已过期关闭，如已付款请联系客服核对迟到付款"
                                if o.status == "closed" else None),
            }
            for o in orders
        ],
    }


@app.get("/api/vip/summary")
def get_my_summary(request: Request, db: Session = Depends(get_db)):
    """悬浮球轻量轮询接口：只返回额度展示所需字段，不返回流水/订单列表。"""
    resolved_uid = resolve_authenticated_user(request)
    if not resolved_uid:
        return {"authenticated": False}
    user = get_or_create_user(db, resolved_uid)
    policy = get_tier_policy(user.tier)
    return {
        "authenticated": True,
        "tier": user.tier,
        "tier_display": policy.display_name,
        "tier_status": describe_tier_status(user.tier, user.tier_expires_at),
        "token_balance": user.token_balance,
        "debt_tokens": int(user.debt_tokens or 0),
        "total_used_tokens": user.total_used_tokens,
        "tier_expires_at": _iso_utc(user.tier_expires_at),
        "low_balance_threshold": LOW_BALANCE_THRESHOLD,
    }


# -------------------- 支付下单与回调接口 --------------------

def _require_csrf(request: Request) -> None:
    """CSRF 防护（批H2）：cookie 鉴权写接口要求自定义头
    X-DT-Requested-With（跨站表单无法携带）且 Origin/Referer（若带）
    必须同源；Bearer/内部签名鉴权不依赖 cookie，豁免。"""
    if request.headers.get(IDENTITY_HEADER):
        return
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return
    host = (request.headers.get("host") or "").strip().lower()
    for header in ("origin", "referer"):
        value = (request.headers.get(header) or "").strip()
        if value:
            origin_host = (urlparse(value).netloc or "").lower()
            if not origin_host or (host and origin_host != host):
                raise HTTPException(status_code=403, detail="CSRF origin check failed")
    if (request.headers.get("x-dt-requested-with") or "").strip().lower() != "fetch":
        raise HTTPException(status_code=403, detail="CSRF token check failed")


async def _read_callback_params(request: Request, db: Session, provider: str) -> dict:
    """回调参数读取+body 字节上限（批H2）：超限 413 拒绝+审计；
    流式累计读取，chunked 无 content-length 同样受限。"""
    limit = max(1024, int(cfg.PAYMENT_CALLBACK_MAX_BODY_BYTES))
    params = {k: str(v) for k, v in request.query_params.items()}
    if len(request.url.query.encode("utf-8")) > limit:
        _record_callback_rejected_audit(db, request, provider, "",
                                        "body_too_large", "via=query")
        db.commit()
        raise HTTPException(status_code=413, detail="Callback body too large")
    if request.method == "POST":
        chunks = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > limit:
                _record_callback_rejected_audit(
                    db, request, provider, "", "body_too_large",
                    f"bytes>{limit}")
                db.commit()
                raise HTTPException(status_code=413, detail="Callback body too large")
            chunks.append(chunk)
        body = b"".join(chunks)
        if body:
            parsed = parse_qs(body.decode("utf-8", errors="replace"),
                              keep_blank_values=True)
            params.update({k: v[0] for k, v in parsed.items()})
    return params


def _reject_if_payments_disabled(db: Session, request: Request, actor: str,
                                 target: str, via: str) -> None:
    """支付关闭模式（PAYMENT_PROVIDER=disabled）：建单/续付 503+审计，
    不建单不生成支付链接。读 cfg 现值（与守卫同源）。"""
    if cfg.PAYMENT_PROVIDER != "disabled":
        return
    record_audit(db, request, actor=actor, action="pay.disabled_rejected",
                 target=target, detail=f"via={via} provider=disabled")
    db.commit()
    raise HTTPException(status_code=503, detail="充值暂未开放")


def _payments_queue_only() -> bool:
    """disabled 关停期真实渠道回调 queue_only：验签照常，已验签成功
    回调入迟到队列不自动履约（见 handle_payment_callback）。"""
    return cfg.PAYMENT_PROVIDER == "disabled"


def _reject_bad_signature(db: Session, request: Request, provider: str,
                          order_no: str):
    """回调验签失败拒绝+审计（伪造/无商户密钥时无法验签均走此路；
    与 disabled 无关，已验签回调不得在此拒绝）。"""
    _record_callback_rejected_audit(db, request, provider,
                                    str(order_no or "")[:128],
                                    "bad_signature")
    db.commit()
    return PlainTextResponse("fail", status_code=400)

@app.post("/api/pay/create")
async def create_order(req: CreateOrderRequest, request: Request, db: Session = Depends(get_db)):
    resolved_uid = resolve_authenticated_user(request)
    if not resolved_uid:
        raise HTTPException(status_code=401, detail="请先登录 DeepTutor 账号")
    _require_csrf(request)
    _reject_if_payments_disabled(db, request, resolved_uid, req.sku_id, "create")

    sku = PRODUCT_SKUS.get(req.sku_id)
    if not sku:
        raise HTTPException(status_code=400, detail="无效的商品套餐")

    # H1 建单幂等：Idempotency-Key 同用户唯一；同 key+同 sku 返回原订单，
    # 同 key 不同 sku 冲突拒绝。key 保留至订单 paid/refunded（审计），
    # 订单 closed/failed 时释放，过期后可复用 key 新建。
    idem_key = (request.headers.get("idempotency-key") or "").strip()[:128] or None
    close_expired_orders(db, user_id=resolved_uid)
    if idem_key:
        existing = (
            db.query(PaymentOrder)
            .filter(PaymentOrder.user_id == resolved_uid,
                    PaymentOrder.idempotency_key == idem_key)
            .first()
        )
        if existing:
            if existing.sku_id != req.sku_id:
                record_audit(db, request, actor=resolved_uid,
                             action="pay.idempotency_conflict", target=existing.order_no,
                             detail=f"existing_sku={existing.sku_id} requested_sku={req.sku_id}")
                db.commit()
                raise HTTPException(status_code=409,
                                    detail="Idempotency-Key 已用于其他商品，请更换后重试")
            if existing.status == "paid":
                return {"order_no": existing.order_no,
                        "expire_at": _iso_utc(existing.expire_at),
                        "provider": existing.provider,
                        "pay_url": f"/vip?paid={existing.order_no}",
                        "idempotent_replay": True}
            if existing.status == "pending":
                if existing.provider != PAYMENT_PROVIDER:
                    record_audit(db, request, actor=resolved_uid,
                                 action="pay.resume_provider_mismatch",
                                 target=existing.order_no,
                                 detail=(f"order_provider={existing.provider} "
                                         f"current_provider={PAYMENT_PROVIDER} via=create_replay"))
                    db.commit()
                    raise HTTPException(
                        status_code=409,
                        detail="该订单的支付通道已切换，无法继续支付，请重新下单")
                try:
                    pay_info = await create_payment_url(
                        existing.order_no, existing.title, existing.amount_fen,
                        provider=existing.provider)
                except Exception:
                    raise HTTPException(status_code=500, detail="支付网关暂不可用，请稍后重试")
                return {"order_no": existing.order_no,
                        "expire_at": _iso_utc(existing.expire_at),
                        "idempotent_replay": True, **pay_info}
            # refunded 等终态：返回原订单状态，不新建
            return {"order_no": existing.order_no,
                    "expire_at": _iso_utc(existing.expire_at),
                    "provider": existing.provider, "status": existing.status,
                    "pay_url": f"/vip?paid={existing.order_no}",
                    "idempotent_replay": True}

    now = datetime.now(timezone.utc)
    pricing = ensure_pricing_version(db, now)
    # 订单号不可预测（审计 M-7）：时间前缀 + 64bit 随机后缀（secrets）
    order_no = f"DT{now.strftime('%Y%m%d%H%M%S')}{secrets.token_hex(8).upper()}"
    order = PaymentOrder(
        order_no=order_no,
        user_id=resolved_uid,
        sku_id=sku.sku_id,
        title=sku.title,
        amount_fen=sku.price_fen,
        provider=PAYMENT_PROVIDER,
        status="pending",
        expire_at=now + timedelta(minutes=ORDER_TTL_MINUTES),
        pricing_version=pricing.version,
        grant_tokens=sku.grant_tokens,
        snapshot_tier=sku.upgrade_tier,
        snapshot_tier_days=sku.tier_days,
        late_payment_status="none",
        callback_count=0,
        idempotency_key=idem_key,
    )
    db.add(order)
    try:
        db.commit()
    except IntegrityError:
        # 并发同 key 建单撞唯一索引：回滚后返回已建订单（参数不一致则冲突）
        db.rollback()
        existing = (
            db.query(PaymentOrder)
            .filter(PaymentOrder.user_id == resolved_uid,
                    PaymentOrder.idempotency_key == idem_key)
            .first()
        ) if idem_key else None
        if existing and existing.sku_id == req.sku_id and existing.status == "pending":
            try:
                pay_info = await create_payment_url(
                    existing.order_no, existing.title, existing.amount_fen,
                    provider=existing.provider)
            except Exception:
                logger.exception("create_order gateway failed order_no=%s", existing.order_no)
                raise HTTPException(status_code=500, detail="支付网关暂不可用，请稍后重试")
            return {"order_no": existing.order_no,
                    "expire_at": _iso_utc(existing.expire_at),
                    "idempotent_replay": True, **pay_info}
        raise HTTPException(status_code=409, detail="Idempotency-Key 冲突，请更换后重试")

    try:
        pay_info = await create_payment_url(order_no, sku.title, sku.price_fen,
                                            provider=order.provider)
    except Exception:
        # 通用错误文案（批H2 关闭 create_order 异常透出）：异常原文只进
        # 服务端日志，前端只见通用提示。
        logger.exception("create_order gateway failed order_no=%s", order_no)
        order.status = "failed"
        order.idempotency_key = None  # 释放 key，允许同 key 重试新建
        db.commit()
        raise HTTPException(status_code=500, detail="支付网关暂不可用，请稍后重试")

    return {"order_no": order_no, "expire_at": _iso_utc(order.expire_at), **pay_info}


@app.post("/api/pay/resume")
async def resume_order(req: ResumeOrderRequest, request: Request, db: Session = Depends(get_db)):
    """为当前用户尚未过期的待支付订单重新获取支付链接（仅本人订单）。"""
    resolved_uid = resolve_authenticated_user(request)
    if not resolved_uid:
        raise HTTPException(status_code=401, detail="请先登录 DeepTutor 账号")
    _require_csrf(request)
    _reject_if_payments_disabled(db, request, resolved_uid, req.order_no, "resume")

    order = db.query(PaymentOrder).filter(PaymentOrder.order_no == req.order_no).first()
    if not order or order.user_id != resolved_uid:
        raise HTTPException(status_code=404, detail="订单不存在")
    close_expired_orders(db, user_id=resolved_uid)
    db.refresh(order)
    if order.status == "pending" and _order_is_expired(order):
        raise HTTPException(status_code=400, detail="订单已过期并关闭，请重新下单")
    if order.status != "pending":
        label = ORDER_STATUS_LABELS.get(order.status, order.status)
        hint = "，请重新下单" if order.status in ("closed", "failed") else ""
        raise HTTPException(
            status_code=400, detail=f"订单状态为「{label}」，无法继续支付{hint}")
    # H1：resume 通道必须与建单 provider 一致；配置已切换通道则拒绝并审计，
    # 不得用新通道生成链接（回调会因 provider 不一致被拒，钱货两空风险）
    if order.provider != PAYMENT_PROVIDER:
        record_audit(db, request, actor=resolved_uid,
                     action="pay.resume_provider_mismatch", target=order.order_no,
                     detail=(f"order_provider={order.provider} "
                             f"current_provider={PAYMENT_PROVIDER} via=resume"))
        db.commit()
        raise HTTPException(status_code=409,
                            detail="该订单的支付通道已切换，无法继续支付，请重新下单")
    try:
        pay_info = await create_payment_url(order.order_no, order.title, order.amount_fen,
                                            provider=order.provider)
    except Exception:
        raise HTTPException(status_code=500, detail="支付网关暂不可用，请稍后重试")
    return {"order_no": order.order_no, "expire_at": _iso_utc(order.expire_at), **pay_info}


@app.get("/api/pay/mock_checkout", response_class=HTMLResponse)
def mock_checkout_page(order_no: str, token: str = "", db: Session = Depends(get_db)):
    _ensure_mock_allowed()
    order = db.query(PaymentOrder).filter(PaymentOrder.order_no == order_no).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.provider != "mock":
        raise HTTPException(status_code=400, detail="该订单不是 mock 通道订单，无法打开模拟收银台")
    if order.status == "pending" and _order_is_expired(order):
        close_expired_orders(db, user_id=order.user_id)
        raise HTTPException(status_code=400, detail="订单已过期并关闭，请重新下单")
    if order.status == "paid":
        raise HTTPException(status_code=400, detail="订单已支付，请勿重复打开收银台")
    if order.status != "pending":
        label = ORDER_STATUS_LABELS.get(order.status, order.status)
        raise HTTPException(status_code=400, detail=f"订单状态为「{label}」，无法支付")
    # 一次性 HMAC token（审计 H-3）：收银台只校验不消费，回调时消费。
    if not verify_mock_token(order.order_no, order.amount_fen, token):
        raise HTTPException(status_code=403, detail="Invalid or expired mock token")
    safe_order_no = html_escape(str(order.order_no))
    safe_token = html_escape(str(token))
    safe_user_id = html_escape(str(order.user_id))
    safe_title = html_escape(str(order.title))
    expire_text = _iso_utc(order.expire_at) or "—"
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="robots" content="noindex,nofollow"><title>模拟收银台 · DeepTutor</title>
<style>
  body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#f3f4f6;color:#1f2937;
    display:flex;justify-content:center;align-items:center;min-height:100vh;margin:0;padding:16px;box-sizing:border-box;}}
  .box{{background:#fff;padding:28px 24px;border-radius:14px;box-shadow:0 4px 20px rgba(0,0,0,0.08);max-width:440px;width:100%;}}
  .brand{{font-size:13px;color:#4b5563;font-weight:600;letter-spacing:.02em;}}
  .env{{display:inline-block;margin:10px 0 4px;padding:4px 10px;border-radius:999px;background:#fef3c7;color:#92400e;font-size:12px;font-weight:700;}}
  h1{{font-size:20px;margin:8px 0 14px;}}
  dl{{margin:0 0 16px;font-size:14px;line-height:1.7;overflow:hidden;}}
  dt{{float:left;clear:left;width:76px;color:#4b5563;}}
  dd{{margin:0 0 4px 76px;word-break:break-all;}}
  .price{{font-size:24px;font-weight:800;color:#1d4ed8;margin:12px 0;}}
  button{{background:#15803d;color:#fff;border:none;padding:12px 20px;min-height:46px;border-radius:10px;
    font-size:15px;font-weight:700;cursor:pointer;width:100%;}}
  button:hover{{background:#166534;}}
  button:focus-visible,a:focus-visible{{outline:2px solid #2563eb;outline-offset:2px;}}
  .links{{display:flex;flex-direction:column;gap:8px;margin-top:14px;text-align:center;font-size:14px;}}
  .links a{{color:#1d4ed8;min-height:44px;display:inline-flex;align-items:center;justify-content:center;text-decoration:none;}}
  .note{{font-size:12px;color:#4b5563;margin-top:14px;line-height:1.6;}}
</style></head><body><main class="box">
<div class="brand">DeepTutor 会员与额度中心</div>
<div class="env" role="status">测试环境 · 本地模拟支付，不会产生真实扣款</div>
<h1>模拟支付收银台 (Mock)</h1>
<dl>
  <dt>订单号</dt><dd>{safe_order_no}</dd>
  <dt>账号</dt><dd>{safe_user_id}</dd>
  <dt>商品</dt><dd>{safe_title}</dd>
  <dt>有效期至</dt><dd>{html_escape(expire_text)}</dd>
</dl>
<div class="price">¥{fen_to_yuan(order.amount_fen)}</div>
<form method="post" action="/api/pay/notify/mock">
  <input type="hidden" name="order_no" value="{safe_order_no}" />
  <input type="hidden" name="token" value="{safe_token}" />
  <button type="submit">模拟支付成功并返回额度中心</button>
</form>
<div class="links">
  <a href="/vip">取消并返回会员中心</a>
  <a href="/">返回 DeepTutor</a>
</div>
<p class="note">该页面仅在本地联调（mock）模式启用；正式收款时会自动关闭。</p>
</main></body></html>"""


@app.post("/api/pay/notify/mock")
async def mock_notify(request: Request, db: Session = Depends(get_db)):
    # mock 非真实渠道：disabled 期 mock 四重门不成立，404（同收银台）
    _ensure_mock_allowed()
    form = await _read_callback_params(request, db, "mock")
    order_no = str(form.get("order_no", ""))
    # 一次性 HMAC token（审计 H-3）：绑定 order_no+amount，用后失效；
    # 无签名/过期/重放/不匹配一律拒绝，不履约。
    order = db.query(PaymentOrder).filter(PaymentOrder.order_no == order_no).first()
    if not order or not verify_mock_token(
        order.order_no, order.amount_fen, str(form.get("token", "")), consume=True
    ):
        return PlainTextResponse("fail", status_code=400)
    # mock 流水号按订单确定性生成，重放回调幂等且不撞 trade_no 唯一约束；
    # 通道/金额/状态分流（迟到入队等）统一走 handle_payment_callback（H1）
    ok, _outcome = await asyncio.to_thread(
        handle_payment_callback,
        db, "mock", order_no,
        trade_no=f"MOCK-{order_no}"[:128],
        ip=_client_ip(request),
    )
    if not ok:
        return PlainTextResponse("fail", status_code=400)
    return RedirectResponse(url=f"/vip?paid={quote(order_no)}", status_code=303)


@app.api_route("/api/pay/notify/epay", methods=["GET", "POST"])
async def epay_notify(request: Request, db: Session = Depends(get_db)):
    params = await _read_callback_params(request, db, "epay")

    if not verify_epay_callback(params):
        return _reject_bad_signature(db, request, "epay",
                                     params.get("out_trade_no", ""))
    if not callback_timestamp_within_window(params):
        _record_callback_rejected_audit(
            db, request, "epay", str(params.get("out_trade_no", ""))[:128],
            "callback_timestamp_out_of_window")
        db.commit()
        return PlainTextResponse("fail", status_code=400)
    if params.get("trade_status") != "TRADE_SUCCESS":
        return PlainTextResponse("fail", status_code=400)

    out_trade_no = str(params.get("out_trade_no", ""))
    # 通道/商户号/金额(快照)/trade_no 校验与状态分流统一处理；
    # 迟到付款入异常队列后回 success 停止网关重试，人工处置
    ok, _outcome = await asyncio.to_thread(
        handle_payment_callback,
        db, "epay", out_trade_no,
        trade_no=str(params.get("trade_no", "")),
        amount_value=params.get("money"),
        merchant_id=params.get("pid"),
        expected_merchant_id=EPAY_PID,
        ip=_client_ip(request),
        queue_only=_payments_queue_only(),
    )
    return PlainTextResponse("success") if ok else PlainTextResponse("fail", status_code=400)


@app.post("/api/pay/notify/xunhu")
async def xunhu_notify(request: Request, db: Session = Depends(get_db)):
    params = await _read_callback_params(request, db, "xunhu")

    if not verify_xunhu_callback(params):
        return _reject_bad_signature(db, request, "xunhu",
                                     params.get("trade_order_id", ""))
    if not callback_timestamp_within_window(params):
        _record_callback_rejected_audit(
            db, request, "xunhu", str(params.get("trade_order_id", ""))[:128],
            "callback_timestamp_out_of_window")
        db.commit()
        return PlainTextResponse("fail", status_code=400)
    if params.get("status") != "OD":
        return PlainTextResponse("fail", status_code=400)

    order_no = str(params.get("trade_order_id", ""))
    ok, _outcome = await asyncio.to_thread(
        handle_payment_callback,
        db, "xunhu", order_no,
        trade_no=str(params.get("transaction_id", "")),
        amount_value=params.get("total_fee"),
        merchant_id=params.get("appid"),
        expected_merchant_id=XUNHU_APPID,
        ip=_client_ip(request),
        queue_only=_payments_queue_only(),
    )
    return PlainTextResponse("success") if ok else PlainTextResponse("fail", status_code=400)


# -------------------- 管理员接口 --------------------

@app.post("/api/admin/set_tier", dependencies=[Depends(verify_admin)])
def admin_set_tier(req: SetTierRequest, request: Request, db: Session = Depends(get_db)):
    if req.tier not in TIER_POLICIES:
        raise HTTPException(status_code=400, detail=f"Unknown tier: {req.tier}")
    if req.tier != "free" and req.days <= 0:
        raise HTTPException(status_code=400, detail="付费会员必须设置大于 0 天的有效期")
    user = get_or_create_user(db, req.user_id)
    now = datetime.now(timezone.utc)
    # 管理员直设为权威覆盖：既有发放事件标 superseded，付费档写 manual 事件，
    # 避免后续重算把管理员设置冲掉；free 则无有效事件、重算为 free。
    for event in grant_events(db, user.user_id):
        event.status = "superseded"
    if req.tier != "free":
        db.add(
            EntitlementEvent(
                user_id=user.user_id,
                order_no=None,
                event_type="manual",
                tier=req.tier,
                tier_days=req.days,
                grant_tokens=0,
                pricing_version=LEGACY_VERSION,
                starts_at=now,
                expires_at=now + timedelta(days=req.days),
                status="active",
                source_key=f"manual:{user.user_id}:{now.isoformat()}:{uuid.uuid4().hex[:8]}",
                detail="admin set_tier",
                created_at=now,
            )
        )
    user.tier = req.tier
    user.tier_expires_at = (
        now + timedelta(days=req.days) if req.tier != "free" else None
    )
    # 批H3：管理员写+审计同事务（原两次 commit 合并，失败整体回滚）
    db.flush()
    debt_offset = net_grant = 0
    if req.grant_tokens > 0:
        # 管理员发放同样先抵扣 debt（H-2）
        debt_offset, net_grant = apply_grant_with_debt_offset(
            db, user, req.grant_tokens, source="admin_set_tier"
        )
    record_audit(
        db,
        request,
        actor="admin",
        action="admin.set_tier",
        target=req.user_id,
        detail=(f"tier={req.tier} days={req.days} grant_tokens={req.grant_tokens} "
                f"debt_offset={debt_offset} net_grant={net_grant}"),
    )
    db.commit()
    db.refresh(user)
    return {
        "ok": True,
        "user_id": user.user_id,
        "tier": user.tier,
        "tier_expires_at": ensure_utc(user.tier_expires_at).isoformat() if user.tier_expires_at else None,
        "granted_tokens": req.grant_tokens,
        "debt_offset_tokens": debt_offset,
        "net_granted_tokens": net_grant,
        "debt_tokens": int(user.debt_tokens or 0),
        "token_balance": user.token_balance,
    }


@app.post("/api/admin/topup", dependencies=[Depends(verify_admin)])
def admin_topup(req: TopupRequest, request: Request, db: Session = Depends(get_db)):
    user = get_or_create_user(db, req.user_id)
    # 管理员发放先抵扣 debt（H-2）
    debt_offset, net_grant = apply_grant_with_debt_offset(
        db, user, req.tokens, source="admin_topup"
    )
    record_audit(
        db,
        request,
        actor="admin",
        action="admin.topup",
        target=req.user_id,
        detail=f"tokens={req.tokens} debt_offset={debt_offset} net_grant={net_grant}",
    )
    db.commit()
    db.refresh(user)
    return {"ok": True, "user_id": user.user_id, "token_balance": user.token_balance,
            "debt_offset_tokens": debt_offset, "net_granted_tokens": net_grant,
            "debt_tokens": int(user.debt_tokens or 0)}


@app.post("/api/admin/users/{user_id}/debt/waive", dependencies=[Depends(verify_admin)])
def admin_waive_debt(
    user_id: str,
    req: DebtWaiveRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """管理员豁免退款欠账 debt_tokens（审计 H-2）：缺省豁免全部，
    传 amount_tokens 部分豁免（不得超过当前 debt）；账本+审计留痕。"""
    user = db.query(UserQuota).filter(UserQuota.user_id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    debt_before = max(0, int(user.debt_tokens or 0))
    waive = debt_before if req.amount_tokens is None else int(req.amount_tokens)
    if waive > debt_before:
        raise HTTPException(
            status_code=400,
            detail=f"豁免量 {waive} 超过当前 debt_tokens {debt_before}")
    if waive > 0:
        result = db.execute(
            update(UserQuota)
            .where(UserQuota.user_id == user_id,
                   UserQuota.debt_tokens >= waive)
            .values(debt_tokens=UserQuota.debt_tokens - waive)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="debt 已变更，请刷新后重试")
        db.add(TokenLedger(
            user_id=user_id, model="debt_waive",
            prompt_tokens=0, completion_tokens=0,
            total_tokens=-waive, weighted_tokens=-waive,
            request_id=f"debt-waive:{user_id}:{uuid.uuid4().hex[:12]}",
            pricing_version=None, multiplier=None, entry_type="debt_waive",
        ))
    record_audit(
        db, request, actor="admin", action="admin.debt_waive", target=user_id,
        detail=(f"waived_tokens={waive} debt_before={debt_before} "
                f"reason={(req.reason or '')[:120]}"),
    )
    db.commit()
    db.refresh(user)
    return {"ok": True, "user_id": user_id, "waived_tokens": waive,
            "debt_tokens": int(user.debt_tokens or 0),
            "token_balance": int(user.token_balance or 0)}


@app.get("/api/admin/orders", dependencies=[Depends(verify_admin)])
def admin_list_orders(
    status: Annotated[Optional[str], Query()] = None,
    user_id: Annotated[Optional[str], Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    db: Session = Depends(get_db),
):
    close_expired_orders(db)
    if status and status not in ORDER_STATUS_LABELS:
        raise HTTPException(status_code=400, detail=f"Unknown status: {status}")
    query = db.query(PaymentOrder)
    if status:
        query = query.filter(PaymentOrder.status == status)
    if user_id:
        query = query.filter(PaymentOrder.user_id == user_id)
    total = query.count()
    rows = (
        query.order_by(PaymentOrder.created_at.desc(), PaymentOrder.order_no.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "orders": [serialize_order(o) for o in rows],
    }


@app.post("/api/admin/orders/{order_no}/refund", dependencies=[Depends(verify_admin)])
def admin_refund_order(
    order_no: str,
    req: RefundRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """人工退款登记（仅全额退款，不支持部分退款）：仅已支付订单可退款；
    按订单快照回收 Token（下限 0），账本 reversal 行记实际回收量
    min(回收前余额, 应回收量)，已消耗差额记 debt_tokens（H-2）；
    冲销该单 entitlement 事件并重算等级。"""
    order = db.query(PaymentOrder).filter(PaymentOrder.order_no == order_no).first()
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    if order.status != "paid":
        label = ORDER_STATUS_LABELS.get(order.status, order.status)
        raise HTTPException(status_code=400, detail=f"仅已支付订单可退款，当前状态：{label}")
    # H1 legacy 正式处置：无快照订单退款必须管理员显式确认已人工核对，
    # 未确认直接 409 不改变任何状态（不得自动放行）
    legacy_refund = order.grant_tokens is None or order.pricing_version in (None, LEGACY_VERSION)
    if legacy_refund and not req.confirm_legacy:
        raise HTTPException(
            status_code=409,
            detail=("legacy 订单无建单快照：请人工核对实际发放/剩余权益后，"
                    "带 confirm_legacy=true 重试，可同时传 manual_clawback_tokens "
                    "与 manual_tier/manual_tier_days 指定处置"))
    if req.manual_tier is not None and req.manual_tier not in TIER_POLICIES:
        raise HTTPException(status_code=400, detail=f"Unknown tier: {req.manual_tier}")
    if req.manual_tier not in (None, "free") and req.manual_tier_days <= 0:
        raise HTTPException(status_code=400, detail="manual_tier 为付费档时 manual_tier_days 必须大于 0")
    now = datetime.now(timezone.utc)
    reason = (req.reason or "").strip()[:255] or None
    claimed = db.execute(
        update(PaymentOrder)
        .where(PaymentOrder.order_no == order_no, PaymentOrder.status == "paid")
        .values(
            status="refunded",
            refunded_at=now,
            refund_reason=reason,
            refund_amount_fen=order.amount_fen,
        )
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="订单状态已变更，请刷新后重试")
    # 回收量以建单快照为准；legacy 订单无快照才回退当前 config。
    # legacy 缺口（登记，H1/H3 前关闭）：无快照回收量可能与实际发放不一致，
    # 且批1 前履约的订单无 entitlement 事件，退款后等级不自动重算，
    # 需人工核对后用 set_tier 处置（见 README/ROADMAP 已知缺口）
    if legacy_refund and req.manual_clawback_tokens is not None:
        # 管理员人工核对后的实际发放量为准，不再回退当前 config
        clawback = int(req.manual_clawback_tokens)
    elif order.grant_tokens is not None:
        clawback = int(order.grant_tokens)
    else:
        sku = PRODUCT_SKUS.get(order.sku_id)
        clawback = sku.grant_tokens if sku else 0
    # 实际回收量：已消耗部分无法从余额回收，账本 reversal 只记实际回收量；
    # 差额记 debt_tokens 欠账（审计 H-2），后续发放先抵扣，管理员可豁免
    user = db.query(UserQuota).filter(UserQuota.user_id == order.user_id).first()
    if user is None:
        user = get_or_create_user(db, order.user_id)
    balance_before = int(user.token_balance or 0)
    actual_clawback = min(balance_before, clawback) if clawback > 0 else 0
    debt_increment = max(0, clawback - actual_clawback)
    if debt_increment > 0:
        db.execute(
            update(UserQuota)
            .where(UserQuota.user_id == order.user_id)
            .values(debt_tokens=case(
                (UserQuota.debt_tokens >= 0, UserQuota.debt_tokens + debt_increment),
                else_=debt_increment,
            ))
            .execution_options(synchronize_session=False)
        )
        db.add(TokenLedger(
            user_id=order.user_id, model="debt_accrual",
            prompt_tokens=0, completion_tokens=0,
            total_tokens=debt_increment, weighted_tokens=0,
            request_id=f"debt-accrual:{order_no}",
            pricing_version=order.pricing_version or LEGACY_VERSION,
            multiplier=None, entry_type="debt_accrual", order_no=order_no,
        ))
    if actual_clawback > 0:
        db.execute(
            update(UserQuota)
            .where(UserQuota.user_id == order.user_id)
            .values(
                token_balance=case(
                    (UserQuota.token_balance >= actual_clawback,
                     UserQuota.token_balance - actual_clawback),
                    else_=0,
                )
            )
            .execution_options(synchronize_session=False)
        )
    tier_before = user.tier if user else "free"
    # entitlement 冲销：该单发放事件 reversed + reversal 事件留痕 + 等级重算
    reversed_events = (
        db.query(EntitlementEvent)
        .filter(
            EntitlementEvent.order_no == order_no,
            EntitlementEvent.event_type.in_(("grant", "deferred")),
            EntitlementEvent.status != "reversed",
        )
        .all()
    )
    for event in reversed_events:
        event.status = "reversed"
        event.reversed_at = now
    db.add(
        EntitlementEvent(
            user_id=order.user_id,
            order_no=order_no,
            event_type="refund_reversal",
            tier=order.snapshot_tier,
            tier_days=int(order.snapshot_tier_days or 0),
            grant_tokens=-clawback,
            pricing_version=order.pricing_version or LEGACY_VERSION,
            status="reversed",
            source_key=f"refund:{order_no}",
            detail=(reason or "")[:200] or None,
            reversed_at=now,
            created_at=now,
        )
    )
    if clawback > 0:
        db.add(
            TokenLedger(
                user_id=order.user_id,
                model="refund_reversal",
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=-actual_clawback,
                weighted_tokens=-actual_clawback,
                request_id=f"refund:{order_no}",
                pricing_version=order.pricing_version or LEGACY_VERSION,
                multiplier=None,
                entry_type="refund_reversal",
                order_no=order_no,
            )
        )
    db.flush()  # autoflush=False：冲销状态先落库再重放
    if user is not None and has_entitlement_events(db, order.user_id):
        recompute_entitlements(db, user, now)
    if legacy_refund and req.manual_tier is not None and user is not None:
        # 人工等级处置：supersede 既有事件 + manual 事件（与 set_tier 同口径），审计留痕
        for event in grant_events(db, user.user_id):
            event.status = "superseded"
        if req.manual_tier != "free":
            db.add(EntitlementEvent(
                user_id=user.user_id, order_no=order_no, event_type="manual",
                tier=req.manual_tier, tier_days=req.manual_tier_days,
                grant_tokens=0, pricing_version=LEGACY_VERSION,
                starts_at=now, expires_at=now + timedelta(days=req.manual_tier_days),
                status="active",
                source_key=f"legacy-refund:{order_no}:{uuid.uuid4().hex[:8]}",
                detail="legacy refund manual tier disposition", created_at=now,
            ))
        user.tier = req.manual_tier
        user.tier_expires_at = (
            now + timedelta(days=req.manual_tier_days) if req.manual_tier != "free" else None
        )
        db.flush()
    record_audit(
        db,
        request,
        actor="admin",
        action="admin.refund_order",
        target=order_no,
        detail=(
            f"user={order.user_id} sku={order.sku_id} amount_fen={order.amount_fen} "
            f"clawback_tokens={clawback} actual_clawback_tokens={actual_clawback} "
            f"debt_increment={debt_increment} "
            f"legacy={int(legacy_refund)} "
            f"confirm_legacy={int(bool(req.confirm_legacy))} "
            f"manual_clawback={req.manual_clawback_tokens} "
            f"manual_tier={req.manual_tier or ''} "
            f"reason={(reason or '')[:120]}"
        ),
    )
    db.commit()
    fresh = db.query(UserQuota).filter(UserQuota.user_id == order.user_id).first()
    tier_after = fresh.tier if fresh else "free"
    return {
        "ok": True,
        "order_no": order_no,
        "status": "refunded",
        "refunded_at": _iso_utc(now),
        "clawback_tokens": clawback,
        "actual_clawback_tokens": actual_clawback,
        "debt_tokens_increment": debt_increment,
        "debt_tokens": int(fresh.debt_tokens or 0) if fresh else debt_increment,
        "legacy": legacy_refund,
        "legacy_warning": (
            "legacy 订单已按人工确认处置：回收量以 manual_clawback_tokens 为准"
            "（未传则回退当前 config）；未传 manual_tier 时等级未自动重算，"
            "请核对后用 set_tier 处置"
            if legacy_refund else None
        ),
        "token_balance": int(fresh.token_balance if fresh else 0),
        "tier_unchanged": tier_after == tier_before,
        "tier": tier_after,
        "tier_expires_at": _iso_utc(fresh.tier_expires_at) if fresh else None,
    }


def _serialize_late_case(case_row: LatePaymentCase, order: Optional[PaymentOrder],
                         now: Optional[datetime] = None) -> dict:
    current = ensure_utc(now) or datetime.now(timezone.utc)
    created = ensure_utc(case_row.created_at)
    age_seconds = int((current - created).total_seconds()) if created else 0
    return {
        "order_no": case_row.order_no,
        "user_id": case_row.user_id,
        "provider": case_row.provider,
        "trade_no": case_row.trade_no,
        "paid_amount_fen": case_row.paid_amount_fen,
        "status": case_row.status,
        "callback_count": case_row.callback_count,
        "created_at": _iso_utc(case_row.created_at),
        "age_seconds": age_seconds,
        # 24 小时处置目标：无外部告警通道，overdue 字段供管理员巡检（明示）
        "sla_hours": LATE_PAYMENT_SLA_HOURS,
        "overdue": case_row.status == "queued" and age_seconds > LATE_PAYMENT_SLA_HOURS * 3600,
        "resolved_at": _iso_utc(case_row.resolved_at),
        "resolved_by": case_row.resolved_by,
        "resolution_note": case_row.resolution_note,
        "order": serialize_order(order) if order else None,
    }


@app.get("/api/admin/late_payments", dependencies=[Depends(verify_admin)])
def admin_list_late_payments(
    status: Annotated[Optional[str], Query()] = "queued",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    db: Session = Depends(get_db),
):
    """迟到付款异常队列：默认只看 queued，带 age/overdue（24h 目标）。"""
    if status and status not in ("queued", "fulfilled", "refund_marked", "all"):
        raise HTTPException(status_code=400, detail=f"Unknown status: {status}")
    query = db.query(LatePaymentCase)
    if status and status != "all":
        query = query.filter(LatePaymentCase.status == status)
    total = query.count()
    rows = (query.order_by(LatePaymentCase.created_at.asc(), LatePaymentCase.id.asc())
            .offset(offset).limit(limit).all())
    now = datetime.now(timezone.utc)
    items = []
    for row in rows:
        order = db.query(PaymentOrder).filter_by(order_no=row.order_no).first()
        items.append(_serialize_late_case(row, order, now))
    return {"total": total, "limit": limit, "offset": offset,
            "sla_hours": LATE_PAYMENT_SLA_HOURS, "items": items}


@app.post("/api/admin/late_payments/{order_no}/resolve", dependencies=[Depends(verify_admin)])
def admin_resolve_late_payment(
    order_no: str,
    req: LatePaymentResolveRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """人工处置迟到付款：fulfill 按订单快照履约；refund_mark 登记渠道已退款。
    同动作重复处置幂等返回，不同动作冲突 409。"""
    case_row = db.query(LatePaymentCase).filter_by(order_no=order_no).first()
    if not case_row:
        raise HTTPException(status_code=404, detail="迟到付款队列项不存在")
    order = db.query(PaymentOrder).filter_by(order_no=order_no).first()
    target_status = "fulfilled" if req.action == "fulfill" else "refund_marked"
    if case_row.status != "queued":
        if case_row.status == target_status:
            return {"ok": True, "idempotent_replay": True,
                    **_serialize_late_case(case_row, order)}
        raise HTTPException(status_code=409,
                            detail=f"该队列项已处置为 {case_row.status}，不可改处置方式")
    now = datetime.now(timezone.utc)
    note = (req.note or "").strip()[:500] or None
    if req.action == "fulfill":
        ok = fulfill_order_idempotent(
            db, order_no, trade_no=case_row.trade_no or "",
            actor="admin:late_payment", ip=_client_ip(request),
            paid_amount_fen=case_row.paid_amount_fen, allow_late=True,
        )
        if not ok:
            raise HTTPException(status_code=409, detail="履约失败，订单状态已变更，请刷新后重试")
        db.refresh(case_row)
        case_row.status = "fulfilled"
    else:
        db.execute(
            update(PaymentOrder)
            .where(PaymentOrder.order_no == order_no)
            .values(
                late_payment_status="rejected",
                refund_amount_fen=case_row.paid_amount_fen,
                refund_trade_no=(req.refund_trade_no or None),
                refund_reason=note,
            )
            .execution_options(synchronize_session=False)
        )
        case_row.status = "refund_marked"
    case_row.resolved_at = now
    case_row.resolved_by = "admin"
    case_row.resolution_note = note
    case_row.updated_at = now
    record_audit(db, request, actor="admin", action="admin.late_payment_resolve",
                 target=order_no,
                 detail=(f"action={req.action} paid_amount_fen={case_row.paid_amount_fen} "
                         f"trade_no={(case_row.trade_no or '')[:80]} "
                         f"refund_trade_no={(req.refund_trade_no or '')[:80]} "
                         f"note={(note or '')[:160]}"))
    db.commit()
    db.refresh(case_row)
    order = db.query(PaymentOrder).filter_by(order_no=order_no).first()
    return {"ok": True, **_serialize_late_case(case_row, order)}


def _day_range(date_str: Optional[str]):
    if date_str:
        try:
            day = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(status_code=400, detail="date 参数格式应为 YYYY-MM-DD")
    else:
        now = datetime.now(timezone.utc)
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return day, day + timedelta(days=1)


def _reconcile_summary(db: Session, start: datetime, end: datetime) -> dict:
    rows = (
        db.query(PaymentOrder)
        .filter(PaymentOrder.created_at >= start, PaymentOrder.created_at < end)
        .all()
    )
    by_status = {key: 0 for key in ORDER_STATUS_LABELS}
    by_provider = {}
    for order in rows:
        by_status[order.status] = by_status.get(order.status, 0) + 1
        bucket = by_provider.setdefault(
            order.provider,
            {
                "orders": 0,
                "paid_orders": 0,
                "paid_amount_fen": 0,
                "refunded_orders": 0,
                "refunded_amount_fen": 0,
            },
        )
        bucket["orders"] += 1
        if order.status in ("paid", "refunded"):
            bucket["paid_orders"] += 1
            bucket["paid_amount_fen"] += order.amount_fen
        if order.status == "refunded":
            bucket["refunded_orders"] += 1
            bucket["refunded_amount_fen"] += order.amount_fen
    paid_total = sum(item["paid_amount_fen"] for item in by_provider.values())
    refund_total = sum(item["refunded_amount_fen"] for item in by_provider.values())
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "timezone": "UTC",
        "orders_total": len(rows),
        "by_status": by_status,
        "by_provider": by_provider,
        "paid_amount_fen": paid_total,
        "paid_amount_yuan": fen_to_yuan(paid_total),
        "refunded_amount_fen": refund_total,
        "refunded_amount_yuan": fen_to_yuan(refund_total),
        "net_amount_fen": paid_total - refund_total,
        "net_amount_yuan": fen_to_yuan(paid_total - refund_total),
    }


@app.get("/api/admin/usage_stats", dependencies=[Depends(verify_admin)])
def admin_usage_stats(
    days: Annotated[int, Query(ge=1, le=90)] = 7,
    granularity: Annotated[str, Query(pattern="^(day|week)$")] = "day",
    top_users: Annotated[int, Query(ge=1, le=100)] = 20,
    user_id: Annotated[Optional[str], Query(max_length=128)] = None,
    model: Annotated[Optional[str], Query(max_length=128)] = None,
    feature: Annotated[Optional[str], Query(max_length=32)] = None,
    db: Session = Depends(get_db),
):
    """批3 用量统计（P0-3）：按模型/功能/用户/时间聚合账本 usage 行。

    调用量/weighted 消耗/占比/时间桶（UTC 日或 ISO 周）；功能维度用
    批2 feature 快照，历史 NULL 归 legacy；可按 user_id/model/feature
    筛选（feature=legacy 筛历史无标签行）。统计数与账本流水对账口径
    见 README「用量统计（批3）」。"""
    return usage_stats(db, days=days, granularity=granularity,
                       top_users=top_users, user_id=user_id, model=model,
                       feature=feature)


@app.get("/admin/usage")
def admin_usage_page():
    """批3 管理员用量页（静态壳，无数据；数据走管理员鉴权接口）。

    管理员在页面内填 X-Admin-Key 后由 JS 请求
    /api/admin/usage_stats（verify_admin 校验密钥+真实 IP 白名单）；
    密钥只存页面内存、不落 storage。"""
    return FileResponse(
        STATIC_DIR / "admin_usage.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/admin/usage.js")
def admin_usage_js():
    """批3 管理员用量页脚本（外置文件）：页面 CSP 为 script-src 'self'
    无 unsafe-inline，内联脚本会被浏览器拦截，故脚本独立成文件由
    同源静态路由下发，不放宽 CSP。脚本无数据，数据仍走鉴权接口。"""
    return FileResponse(
        STATIC_DIR / "admin_usage.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


# ---- 批N3 管理配置页（仅 18081 管理面；公网 Caddy 403 + verify_admin）----

class AdminConfigPutRequest(BaseModel):
    expected_version: int = Field(ge=0)
    state: dict
    # 供应商 key 只写：缺席=保留、空串=清除、非空=更换；永不回显
    provider_keys: dict = Field(default_factory=dict)


class AdminConfigTestRequest(BaseModel):
    api_base: str = Field(max_length=512)
    api_key: str = Field(default="", max_length=4096)
    provider_name: str = Field(default="", max_length=64)


def _admin_config_row(db: Session) -> AdminConfigState:
    row = db.get(AdminConfigState, 1)
    if row is None:
        row = AdminConfigState(id=1, version=0, config_json="{}",
                               secrets_json="{}")
        db.add(row)
        db.flush()
    return row


def _require_master_key():
    if not acfg.master_key_configured():
        raise HTTPException(
            status_code=503,
            detail="管理配置未启用：服务器 .env 未配置 ADMIN_CONFIG_MASTER_KEY")


def _require_admin_csrf(x_csrf_token: Optional[str]):
    if not acfg.verify_csrf_token(x_csrf_token):
        raise HTTPException(status_code=403, detail="CSRF token 无效或过期")


@app.get("/admin/config")
def admin_config_page():
    """批N3 管理配置页静态壳（无数据；数据走管理员鉴权接口）。

    仅应经 18081 管理面（SSH 隧道）访问：公网 Caddy 对 /admin/config*
    与 /api/admin/* 一律 403，接口层 verify_admin 再验密钥+来源白名单。
    """
    return FileResponse(
        STATIC_DIR / "admin_config.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/admin/config.js")
def admin_config_js():
    return FileResponse(
        STATIC_DIR / "admin_config.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


def _provider_origin(provider: dict) -> str:
    return acfg.validate_api_base(provider["api_base"])[2]


@app.get("/api/admin/config", dependencies=[Depends(verify_admin)])
def admin_config_get(db: Session = Depends(get_db)):
    """读当前配置：key 只回 key_set/更新时间，不回明文、尾4、指纹。

    needs_refill=True 表示 key 绑定 host 已变更、旧格式无绑定或
    主密钥已轮换（密文 MAC 不符），须手工重填（必修 1/7）。
    """
    _require_master_key()
    row = _admin_config_row(db)
    try:
        state = (acfg.validate_state(json.loads(row.config_json))
                 if row.version else acfg.default_state())
    except acfg.ConfigError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"已存配置不符合现行校验（{exc}）；请登记端口白名单或修正后重试")
    secrets_meta = json.loads(row.secrets_json or "{}")
    key_status = {}
    for p in state["providers"]:
        meta = secrets_meta.get(p["name"]) or {}
        key_status[p["name"]] = {
            "key_set": bool(meta.get("cipher")),
            "key_updated_at": meta.get("updated_at"),
            "needs_refill": bool(meta.get("cipher")) and acfg.secret_needs_refill(
                meta, p["name"], _provider_origin(p)),
        }
    return {
        "version": row.version,
        "state": state,
        "key_status": key_status,
        "litellm_path_configured": bool(cfg.ADMIN_CONFIG_LITELLM_PATH),
        # 热重载降级口径：未配 reload 端点只生成文件、待重启生效
        "reload_configured": bool(cfg.ADMIN_CONFIG_RELOAD_URL),
    }


@app.post("/api/admin/config/csrf", dependencies=[Depends(verify_admin)])
def admin_config_csrf():
    _require_master_key()
    return {"csrf_token": acfg.issue_csrf_token(),
            "expires_in": acfg.CSRF_TTL_SECONDS}


def _no_redirect_opener():
    """reload 不跟随重定向的 opener：3xx 一律判失败。

    urllib 默认跟随 301/302/303/307/308 并把 Authorization
    （LiteLLM master key）带到重定向目标，目标可被指向私网/
    外部地址（SSRF + 密钥外带）；reload 端点只认直连 2xx。
    """
    import urllib.request

    class _Handler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None  # 不跟随：上层收到 HTTPError 判失败

    return urllib.request.build_opener(_Handler())


def _reload_host_allowed(host: str) -> bool:
    """reload 主机策略（复审必修）：只准内网 LiteLLM 端点。

    请求带 LiteLLM master key，只发往回环/私网 IP、单标签
    Docker 服务名（如 litellm）、.local/.internal 内网名或
    显式 allowlist 主机；公网域名/IP、云元数据（169.254.169.254
    等链路本地、metadata.google.internal）一律拒绝，防配置
    误填/被改后 master key 外带或打内网元数据服务。
    """
    import ipaddress
    host_l = (host or "").lower().rstrip(".")
    # 单标签纯数字/十六进制主机（如 2130706433、2852039166、
    # 0x7f000001、0xa9fea9fe）下游可能按非规范 IP 解析，绕过
    # IP 字面校验直达回环/元数据，一律拒绝（allowlist
    # 也不放行；内网端点请用规范 IP 或服务名）。
    if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", host_l):
        return False
    if host_l in cfg.ADMIN_CONFIG_TEST_ALLOW_HOSTS:
        return True
    if host_l in ("metadata.google.internal", "metadata.goog",
                  "instance-data"):
        return False
    try:
        ip = ipaddress.ip_address(host_l)
    except ValueError:
        ip = None
    if ip is not None:
        # 只认回环/RFC1918/ULA；is_private 还含文档段/CGNAT 等，
        # 不按它放行，元数据链路本地更不在内。
        return any(ip in ipaddress.ip_network(net) for net in (
            "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12",
            "192.168.0.0/16", "::1/128", "fc00::/7"))
    if host_l == "localhost" or host_l.endswith((".localhost", ".local",
                                                 ".internal")):
        return True
    # 单标签主机名=Docker/内网服务名（litellm）；带点公网域名拒绝
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]*", host_l))


def _attempt_litellm_reload() -> bool:
    import urllib.error
    import urllib.request
    url = cfg.ADMIN_CONFIG_RELOAD_URL or ""
    parsed = urlparse(url)
    # 端点来自服务器 .env（运营者配置），仍做纵深校验：拒凭据/
    # fragment/控制字符，防配置误填把 master key 发往异处。
    if parsed.scheme not in ("http", "https") or not parsed.hostname \
            or parsed.username or parsed.password or parsed.fragment \
            or any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in url):
        return False
    if not _reload_host_allowed(parsed.hostname):
        return False
    req = urllib.request.Request(
        url, data=b"{}", method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {cfg.LITELLM_MASTER_KEY}"})
    opener = _no_redirect_opener()
    try:
        with opener.open(req, timeout=5) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _cas_update_admin_config(db: Session, expected_version: int,
                             config_json: str, secrets_json: str) -> bool:
    """乐观锁 CAS（必修 2）：条件 UPDATE 校验 rowcount，防并发覆盖。

    rowcount!=1 表示已被他人保存（或行不存在），调用方须回滚文件
    并回 409，不得按读到的旧 version 直接落库。
    """
    result = db.execute(
        update(AdminConfigState)
        .where(AdminConfigState.id == 1,
               AdminConfigState.version == expected_version)
        .values(version=expected_version + 1,
                config_json=config_json,
                secrets_json=secrets_json,
                updated_at=datetime.now(timezone.utc)))
    return result.rowcount == 1


def _restore_generated_and_verify(path: Path, old_content) -> bool:
    """回滚生成文件并校验 reload（必修 3）。

    恢复旧文件后若配了 reload 端点，须再次 reload 确认 LiteLLM
    实际加载的是旧配置；校验失败返回 False，调用方不得宣称
    「已回滚生效」，须提示人工核对。未配 reload 端点时文件恢复
    即回滚完成（待重启口径），返回 True。
    """
    acfg.restore_file(path, old_content)
    if not cfg.ADMIN_CONFIG_RELOAD_URL:
        return True
    try:
        return bool(_attempt_litellm_reload())
    except Exception:
        return False


# PUT 全程锁（复审必修）：读行→生成文件→reload→CAS→commit
# 全程串行，防两个并发保存交错写文件/reload 旧新配置、CAS 后
# 文件与 DB 版本错位。billing 单 worker，进程锁即全程锁。
_admin_config_put_lock = threading.Lock()


@app.put("/api/admin/config", dependencies=[Depends(verify_admin)])
def admin_config_put(req: AdminConfigPutRequest, request: Request,
                     x_csrf_token: Optional[str] = Header(default=None),
                     db: Session = Depends(get_db)):
    with _admin_config_put_lock:
        return _admin_config_put_locked(req, request,
                                        x_csrf_token=x_csrf_token, db=db)


def _admin_config_put_locked(req: AdminConfigPutRequest, request: Request,
                             x_csrf_token: Optional[str] = None,
                             db: Session = Depends(get_db)):
    """保存配置：CAS 版本冲突 409；生成文件原子替换，reload 失败
    回滚并校验 reload、不落库；倍率 commit 后应用并生成新
    pricing_version；审计脱敏（不记 key 任何片段）。

    必修口径：key 绑 host（变更须重填）、主密钥轮换后旧密文须
    手工重填、清空 key 删除生成明文（目录 0700）、无生成标记的
    在用配置不覆盖不删除。
    """
    _require_master_key()
    _require_admin_csrf(x_csrf_token)
    try:
        state = acfg.validate_state(req.state)
    except acfg.ConfigError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    row = _admin_config_row(db)
    if req.expected_version != row.version:
        raise HTTPException(
            status_code=409,
            detail=f"版本冲突：当前 version={row.version}，请刷新后重试")
    try:
        prev_state = (acfg.validate_state(json.loads(row.config_json))
                      if row.version else acfg.default_state())
    except acfg.ConfigError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"已存配置不符合现行校验（{exc}）；请登记端口白名单或修正后重试")
    prev_secrets = json.loads(row.secrets_json or "{}")
    secrets_meta = dict(prev_secrets)
    providers_by_name = {p["name"]: p for p in state["providers"]}
    provider_names = set(providers_by_name)
    key_changed = []
    cleared_names = set()
    now_iso = datetime.now(timezone.utc).isoformat()
    for name, value in (req.provider_keys or {}).items():
        if name not in provider_names:
            raise HTTPException(status_code=422,
                                detail=f"provider_keys 含未登记供应商 {name!r}")
        if not isinstance(value, str) or len(value) > 4096:
            raise HTTPException(status_code=422, detail="key 格式非法")
        if value == "":
            cleared_names.add(name)
            if name in secrets_meta:
                del secrets_meta[name]
                key_changed.append(name)
        else:
            try:
                acfg.validate_provider_key(value)
            except acfg.ConfigError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            origin = _provider_origin(providers_by_name[name])
            secrets_meta[name] = {
                "cipher": acfg.encrypt_secret(
                    value, aad=acfg.secret_aad(name, origin)),
                "host": origin,
                "updated_at": now_iso,
            }
            key_changed.append(name)
    # 已删除供应商的密文一并清除，不留孤儿密钥
    for name in list(secrets_meta):
        if name not in provider_names:
            del secrets_meta[name]
            key_changed.append(name)
    # 必修 1/7：保留的旧 key 若 host 已变更、无绑定（旧格式）或
    # 主密钥轮换后 MAC 不符，一律拒绝沿用，须手工重填或清除。
    needs_refill = [
        p["name"] for p in state["providers"]
        if secrets_meta.get(p["name"]) and acfg.secret_needs_refill(
            secrets_meta[p["name"]], p["name"], _provider_origin(p))]
    if needs_refill:
        raise HTTPException(
            status_code=422,
            detail=(f"供应商 {','.join(sorted(needs_refill))} 的 key "
                    "绑定主机已变更或主密钥已轮换，须手工重填 key "
                    "后再保存（旧 key 不沿用、不带到新主机）"))

    active = state["active_provider"]
    active_meta = secrets_meta.get(active) if active else None
    if active and not active_meta:
        # 首次保存 active 无 key 拒绝半成品；显式清空或此前已清空
        # 则允许保存并删除生成明文（必修 4）。
        already_cleared = bool(row.version) \
            and prev_state["active_provider"] == active \
            and active not in prev_secrets
        if active not in cleared_names and not already_cleared:
            raise HTTPException(
                status_code=422,
                detail="active 供应商未设置 key，拒绝保存（防生成无 key 配置）")

    # 生成/清空 LiteLLM config（文件先行，失败回滚不落库）
    reload_status = "not_generated"
    generated_path = (Path(cfg.ADMIN_CONFIG_LITELLM_PATH)
                      if cfg.ADMIN_CONFIG_LITELLM_PATH else None)
    old_content = None
    file_touched = False
    if active and active_meta:
        if generated_path is not None:
            if generated_path.exists() and not acfg.is_generated_plaintext(
                    generated_path):
                raise HTTPException(
                    status_code=422,
                    detail=("生成落点已有无管理页标记的在用配置，"
                            "拒绝覆盖（防覆盖生产在用 key 配置）；"
                            "请人工核对迁移后再保存"))
            try:
                plain = acfg.decrypt_secret(
                    active_meta["cipher"],
                    aad=acfg.secret_aad(
                        active, _provider_origin(providers_by_name[active])))
                content = acfg.render_litellm_config(state, plain)
            except Exception as exc:
                raise HTTPException(status_code=422,
                                    detail=f"生成 LiteLLM config 失败：{exc}")
            try:
                old_content = acfg.atomic_write(generated_path, content)
            except OSError as exc:
                raise HTTPException(
                    status_code=503,
                    detail=f"写入 LiteLLM config 失败，未保存：{exc}")
            file_touched = True
            if cfg.ADMIN_CONFIG_RELOAD_URL:
                try:
                    ok = _attempt_litellm_reload()
                except Exception:
                    ok = False
                if not ok:
                    verified = _restore_generated_and_verify(
                        generated_path, old_content)
                    record_audit(
                        db, request, actor="admin",
                        action="admin.config_reload_failed",
                        target=active,
                        detail=(f"version={row.version} reload="
                                + ("failed_rolled_back" if verified
                                   else "failed_rollback_reload_failed")))
                    db.commit()
                    raise HTTPException(
                        status_code=502,
                        detail=("LiteLLM 热重载失败，已回滚旧配置并校验 "
                                "reload，未保存" if verified else
                                "LiteLLM 热重载失败，旧文件已恢复但回滚 "
                                "reload 校验失败，未保存；须人工核对 "
                                "LiteLLM 实际加载配置"))
                reload_status = "reloaded"
            else:
                # 文档降级：未配 reload 端点不宣称热重载
                reload_status = "generated_pending_restart"
    elif generated_path is not None:
        # 无 active / active key 已清空：删除生成明文不留残留；
        # 无标记在用配置不动并如实回报（必修 4）。
        status, old_content = acfg.delete_generated_plaintext(generated_path)
        if status == "deleted":
            file_touched = True
            reload_status = "cleared_pending_restart"
        elif status == "external":
            reload_status = "cleared_external_config_left"
        elif cleared_names or not active:
            reload_status = "cleared_pending_restart"

    new_version = req.expected_version + 1
    try:
        if not _cas_update_admin_config(
                db, req.expected_version,
                json.dumps(state, ensure_ascii=False, sort_keys=True),
                json.dumps(secrets_meta, ensure_ascii=False,
                           sort_keys=True)):
            db.rollback()
            verified = True
            if file_touched:
                verified = _restore_generated_and_verify(
                    generated_path, old_content)
            raise HTTPException(
                status_code=409,
                detail=("版本冲突：配置已被他人保存，请刷新后重试"
                        + ("" if verified else
                           "；生成文件已恢复但回滚 reload 校验失败，"
                           "须人工核对 LiteLLM 实际加载配置")))
        # 倍率 commit 后才应用（复审必修）：价格版本行按待保存
        # 倍率快照与配置同事务生成，commit 前进程仍按旧倍率+
        # 旧 pricing_version 计费，不出现未落库倍率先行生效、
        # commit 失败还要回滚进程状态的窗口。
        snapshot = current_snapshot()
        snapshot["model_multipliers"] = dict(
            sorted(state["model_multipliers"].items()))
        snapshot["feature_multipliers"] = dict(
            sorted(state["feature_multipliers"].items()))
        snapshot["feature_min_tokens"] = dict(
            sorted(state["feature_min_tokens"].items()))
        pricing_row = ensure_pricing_version(db, snapshot=snapshot)
        record_audit(
            db, request, actor="admin", action="admin.config_update",
            target=active or "-",
            detail=(f"version={new_version} "
                    f"providers={','.join(sorted(provider_names)) or '-'} "
                    f"key_changed={','.join(sorted(set(key_changed))) or '-'} "
                    f"pricing_version={pricing_row.version} "
                    f"reload={reload_status}"))
        db.commit()
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        if file_touched:
            if not _restore_generated_and_verify(generated_path,
                                                 old_content):
                logger.error(
                    "admin config rollback reload verification failed; "
                    "manual check of LiteLLM loaded config required")
        raise
    # commit 成功后才把倍率应用到进程（见上）
    acfg.apply_multipliers(state)
    return {"version": new_version,
            "pricing_version": pricing_row.version,
            "reload_status": reload_status}


@app.post("/api/admin/config/test-connection",
          dependencies=[Depends(verify_admin)])
def admin_config_test_connection(
        req: AdminConfigTestRequest, request: Request,
        x_csrf_token: Optional[str] = Header(default=None),
        db: Session = Depends(get_db)):
    """测试连接（SSRF 防护见 admin_config.test_connection）；审计不记 key。"""
    _require_master_key()
    _require_admin_csrf(x_csrf_token)
    api_key = req.api_key
    if not api_key and req.provider_name:
        # 已存 key 只准发往其绑定 host（必修 1）：api_base 主机与
        # 绑定不一致、旧格式无绑定或主密钥轮换后，一律拒绝使用，
        # 须手工重填或显式提供新 key，不得把在用 key 带到新主机。
        row = _admin_config_row(db)
        meta = (json.loads(row.secrets_json or "{}")
                .get(req.provider_name) or {})
        if meta.get("cipher"):
            try:
                _norm, _parsed, origin = acfg.validate_api_base(req.api_base)
            except acfg.ConfigError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            if acfg.secret_needs_refill(meta, req.provider_name, origin):
                raise HTTPException(
                    status_code=422,
                    detail=("已存 key 绑定主机与 api_base 不一致或主密钥"
                            "已轮换，拒绝使用旧 key；请手工重填"))
            try:
                api_key = acfg.decrypt_secret(
                    meta["cipher"],
                    aad=acfg.secret_aad(req.provider_name, origin))
            except Exception:
                raise HTTPException(status_code=422,
                                    detail="已存 key 解密失败（主密钥不符？）")
    if not api_key:
        raise HTTPException(status_code=422, detail="未提供 key 且无已存 key")
    try:
        result = acfg.test_connection(req.api_base, api_key)
    except acfg.ConfigError as exc:
        record_audit(db, request, actor="admin",
                     action="admin.config_test_connection",
                     target=req.provider_name or "-",
                     detail=f"result=rejected reason={exc}")
        db.commit()
        raise HTTPException(status_code=422, detail=str(exc))
    except OSError as exc:
        record_audit(db, request, actor="admin",
                     action="admin.config_test_connection",
                     target=req.provider_name or "-",
                     detail=f"result=unreachable host={result_host(req.api_base)}")
        db.commit()
        raise HTTPException(status_code=502,
                            detail=f"连接失败：{type(exc).__name__}")
    record_audit(db, request, actor="admin",
                 action="admin.config_test_connection",
                 target=req.provider_name or "-",
                 detail=(f"result={'ok' if result['ok'] else 'http_error'} "
                         f"status={result['status_code']} "
                         f"host={result['host']}"))
    db.commit()
    return result


def result_host(api_base: str) -> str:
    return urlparse(api_base or "").hostname or "-"


@app.get("/api/admin/feature_usage", dependencies=[Depends(verify_admin)])
def admin_feature_usage(days: int = 7, db: Session = Depends(get_db)):
    """批2 观察指标：近 N 天按功能用量/最低消费命中率（账本 usage 行）。

    观察一周口径见 README「功能倍率（批2）」：调用量、weighted 占比、
    最低消费命中率、单次均值；历史无标签行归 legacy 桶不伪造。"""
    days = max(1, min(int(days or 7), 90))
    start = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (db.query(TokenLedger)
            .filter(TokenLedger.entry_type == "usage",
                    TokenLedger.created_at >= start).all())
    by_feature = {}
    for row in rows:
        feat = row.feature or "legacy"
        b = by_feature.setdefault(feat, {"calls": 0, "total_tokens": 0,
                                         "weighted_tokens": 0, "min_charge_hits": 0})
        b["calls"] += 1
        b["total_tokens"] += int(row.total_tokens or 0)
        b["weighted_tokens"] += int(row.weighted_tokens or 0)
        if row.min_charge_applied:
            b["min_charge_hits"] += 1
    total_weighted = sum(b["weighted_tokens"] for b in by_feature.values()) or 1
    for b in by_feature.values():
        b["min_charge_hit_rate"] = round(b["min_charge_hits"] / b["calls"], 4) if b["calls"] else 0
        b["weighted_share"] = round(b["weighted_tokens"] / total_weighted, 4)
        b["avg_weighted_per_call"] = round(b["weighted_tokens"] / b["calls"], 1) if b["calls"] else 0
    return {"days": days, "start": start.isoformat(), "by_feature": by_feature,
            "feature_multipliers": dict(cfg.FEATURE_MULTIPLIERS),
            "feature_min_tokens": dict(cfg.FEATURE_MIN_TOKENS)}


@app.get("/api/admin/reconcile", dependencies=[Depends(verify_admin)])
def admin_reconcile(
    date: Annotated[Optional[str], Query()] = None, db: Session = Depends(get_db)
):
    close_expired_orders(db)
    start, end = _day_range(date)
    return _reconcile_summary(db, start, end)


def _csv_cell(value) -> str:
    if value is None:
        return ""
    text_value = str(value)
    if text_value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text_value
    return text_value


@app.get("/api/admin/reconcile/export", dependencies=[Depends(verify_admin)])
def admin_reconcile_export(
    date: Annotated[Optional[str], Query()] = None, db: Session = Depends(get_db)
):
    """按订单创建时间（UTC 自然日）导出对账 CSV。"""
    close_expired_orders(db)
    start, end = _day_range(date)
    rows = (
        db.query(PaymentOrder)
        .filter(PaymentOrder.created_at >= start, PaymentOrder.created_at < end)
        .order_by(PaymentOrder.created_at.asc(), PaymentOrder.order_no.asc())
        .limit(10000)  # L-10：导出行数上限，防大范围导出拖垮服务
        .all()
    )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "order_no", "user_id", "sku_id", "title", "amount_fen", "provider",
            "status", "status_label", "trade_no", "created_at", "paid_at",
            "expire_at", "closed_at", "refunded_at", "refund_reason",
        ]
    )
    for order in rows:
        writer.writerow(
            [
                _csv_cell(order.order_no),
                _csv_cell(order.user_id),
                _csv_cell(order.sku_id),
                _csv_cell(order.title),
                order.amount_fen,
                _csv_cell(order.provider),
                _csv_cell(order.status),
                _csv_cell(ORDER_STATUS_LABELS.get(order.status, order.status)),
                _csv_cell(order.trade_no),
                _csv_cell(_iso_utc(order.created_at)),
                _csv_cell(_iso_utc(order.paid_at)),
                _csv_cell(_iso_utc(order.expire_at)),
                _csv_cell(_iso_utc(order.closed_at)),
                _csv_cell(_iso_utc(order.refunded_at)),
                _csv_cell(order.refund_reason),
            ]
        )
    filename = f"orders-{start.strftime('%Y%m%d')}.csv"
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/admin/audit", dependencies=[Depends(verify_admin)])
def admin_audit(
    action: Annotated[Optional[str], Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    db: Session = Depends(get_db),
):
    query = db.query(AuditLog)
    if action:
        query = query.filter(AuditLog.action == action)
    rows = query.order_by(AuditLog.id.desc()).offset(offset).limit(limit).all()  # L-9 分页
    return {
        "logs": [
            {
                "id": row.id,
                "actor": row.actor,
                "action": row.action,
                "target": row.target,
                "detail": row.detail,
                "ip": row.ip,
                "created_at": _iso_utc(row.created_at),
            }
            for row in rows
        ]
    }


class DeadLetterActionRequest(BaseModel):
    action: str = Field(pattern="^(replay|abandon)$")
    limit: int = Field(default=100, ge=1, le=1000)
    reason: Optional[str] = None


@app.get("/api/admin/dead_letters", dependencies=[Depends(verify_admin)])
def admin_list_dead_letters(
        limit: Annotated[int, Query(ge=1, le=1000)] = 100):
    """M-4 死信列表：先过滤已处置/畸形再截 limit，队首毒丸不挡后续
    正常记录；畸形记录单列 malformed_records 供 abandon 终释放。"""
    pending = pending_dead_letters(cfg.DEDUCT_DEAD_LETTER_PATH)
    actionable = [r for r in pending if not is_malformed_dead_letter(r)]
    malformed = [r for r in pending if is_malformed_dead_letter(r)]
    return {"pending": len(pending),
            "pending_actionable": len(actionable),
            "pending_malformed": len(malformed),
            "records": actionable[:limit],
            "malformed_records": malformed[:limit]}


@app.post("/api/admin/dead_letters/action", dependencies=[Depends(verify_admin)])
def admin_dead_letter_action(req: DeadLetterActionRequest, request: Request,
                             db: Session = Depends(get_db)):
    """M-4 死信重放/终释放（批H3，毒丸热修）：遍历先过滤已处置，replay
    再跳过畸形记录凑满 limit（先过滤后截取）；abandon 含畸形记录
    （合成状态键终释放）；单条隔离——一条校验/落账失败只计 skipped
    并回滚该条，不影响其余记录。replay 逐条提交账本，审计与
    sidecar 状态在整批后落盘（账本幂等键防重复补扣）。"""
    path = cfg.DEDUCT_DEAD_LETTER_PATH
    state = load_dead_letter_state(path)
    pending = pending_dead_letters(path)
    replayed = abandoned = skipped = malformed_skipped = 0
    processed = 0
    for rec in pending:
        if processed >= req.limit:
            break
        state_key = dead_letter_state_key(rec)
        if state_key in state:
            continue  # 本批内重复 request_id / 已处置：不占 limit
        if req.action == "abandon":
            state[state_key] = {
                "status": "abandoned", "reason": (req.reason or "")[:200],
                "malformed": is_malformed_dead_letter(rec),
                "at": datetime.now(timezone.utc).isoformat()}
            abandoned += 1
            processed += 1
            continue
        if is_malformed_dead_letter(rec):
            malformed_skipped += 1
            skipped += 1
            continue  # 毒丸跳过不占 limit，继续凑满后续正常记录
        key = dead_letter_key(rec)
        user_id = dead_letter_user_id(rec)
        payload = rec.get("payload") or {}
        try:
            total = dead_letter_token_value(payload, "total_tokens")
            prompt = dead_letter_token_value(payload, "prompt_tokens")
            completion = dead_letter_token_value(payload,
                                                 "completion_tokens")
            model = str(payload.get("model") or "unknown")
            weighted, feat, fmult, min_hit = calc_charge(
                model, total, payload.get("feature"))
            existing = (db.query(TokenLedger)
                        .filter(TokenLedger.user_id == user_id,
                                TokenLedger.request_id == key).first())
            if not existing:
                get_or_create_user(db, user_id)
                db.execute(
                    update(UserQuota).where(UserQuota.user_id == user_id)
                    .values(token_balance=case(
                        (UserQuota.token_balance >= weighted,
                         UserQuota.token_balance - weighted), else_=0),
                        total_used_tokens=UserQuota.total_used_tokens + weighted)
                    .execution_options(synchronize_session=False))
                pricing = ensure_pricing_version(db)
                db.add(TokenLedger(
                    user_id=user_id, model=model,
                    prompt_tokens=prompt, completion_tokens=completion,
                    total_tokens=total, weighted_tokens=weighted,
                    request_id=key, pricing_version=pricing.version,
                    multiplier=cfg.MODEL_MULTIPLIERS.get(model),
                    feature=feat, feature_multiplier=fmult,
                    min_charge_applied=min_hit, entry_type="usage"))
            db.commit()  # 单条隔离：逐条提交，失败只回滚本条
        except Exception:
            db.rollback()
            skipped += 1
            continue
        state[state_key] = {"status": "replayed",
                            "at": datetime.now(timezone.utc).isoformat(),
                            "already_ledgered": bool(existing)}
        replayed += 1
        processed += 1
    record_audit(db, request, actor="admin", action=f"admin.dead_letter_{req.action}",
                 target="dead_letters",
                 detail=f"replayed={replayed} abandoned={abandoned} skipped={skipped} malformed_skipped={malformed_skipped} reason={(req.reason or '')[:120]}")
    db.commit()
    save_dead_letter_state(path, state)
    inc_metric(f"dead_letter_{req.action}_total", replayed + abandoned)
    return {"ok": True, "action": req.action, "replayed": replayed,
            "abandoned": abandoned, "skipped": skipped,
            "malformed_skipped": malformed_skipped,
            "pending_remaining": len(pending_dead_letters(path))}


@app.get("/api/admin/uid_audit", dependencies=[Depends(verify_admin)])
def admin_uid_audit(db: Session = Depends(get_db)):
    """canonical claim 存量核对（批H3）：只读统计存量 uid 形态与样本，
    切换 DEEPTUTOR_JWT_UID_CLAIM 前与原生签发对照（见 README 迁移提醒）。"""
    report = audit_stored_uids(db)
    report["configured_uid_claim"] = cfg.DEEPTUTOR_JWT_UID_CLAIM
    report["issuer_configured"] = bool(cfg.DEEPTUTOR_JWT_ISSUER)
    report["audience_configured"] = bool(cfg.DEEPTUTOR_JWT_AUDIENCE)
    return report
