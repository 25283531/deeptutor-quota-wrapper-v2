"""
独立会员分级、悬浮球接口与支付回调服务 (Billing Service v2)
"""

import hmac
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html import escape as html_escape
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .auth_utils import (
    IDENTITY_HEADER,
    resolve_authenticated_user,
    verify_internal_identity,
)
from .config import (
    ADMIN_API_KEY,
    EPAY_PID,
    INTERNAL_API_SECRET,
    PAYMENT_PROVIDER,
    PRODUCT_SKUS,
    TIER_POLICIES,
    XUNHU_APPID,
    calc_weighted_tokens,
    get_tier_policy,
    is_admin_ip_allowed,
    is_model_allowed,
    mock_payments_allowed,
    price_per_million_yuan,
    validate_runtime_config,
)
from .database import PaymentOrder, SessionLocal, TokenLedger, UserQuota, engine, init_db
from .membership import (
    apply_tier_entitlement,
    describe_tier_status,
    ensure_utc,
    normalize_tier,
    tier_changed,
)
from .payment import create_payment_url, verify_epay_callback, verify_xunhu_callback
from .quota_engine import quota_engine

def on_startup():
    validate_runtime_config()
    init_db()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # 使用 lifespan 而非已弃用的 @app.on_event("startup")，兼容新版 FastAPI/Starlette
    on_startup()
    yield


app = FastAPI(title="DeepTutor External Billing & Payment Service", version="2.0.0", lifespan=_lifespan)
STATIC_DIR = Path(__file__).parent / "static"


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


def verify_admin(request: Request, x_admin_key: Optional[str] = Header(default=None)):
    if (
        not ADMIN_API_KEY
        or not x_admin_key
        or not hmac.compare_digest(x_admin_key, ADMIN_API_KEY)
    ):
        raise HTTPException(status_code=403, detail="Invalid admin key")
    client_host = request.client.host if request.client else ""
    if not is_admin_ip_allowed(client_host):
        raise HTTPException(status_code=403, detail="Admin source not allowed")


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
    """支付回调要素绑定校验（必须在幂等履约/已支付判定之前执行）。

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
        try:
            paid_yuan = Decimal(str(amount_value).strip())
        except (InvalidOperation, ValueError):
            return False
        if not paid_yuan.is_finite():
            return False
        expected_yuan = Decimal(int(order.amount_fen)) / Decimal(100)
        if paid_yuan != expected_yuan:
            return False
    return True


def require_signed_identity(request: Request, user_id: str) -> str:
    """内部接口必须携带与 user_id 一致的服务间签名身份令牌。"""
    signed = request.headers.get(IDENTITY_HEADER)
    if not signed:
        raise HTTPException(status_code=403, detail="Missing internal identity token")
    identity_uid = verify_internal_identity(signed)
    if not identity_uid or identity_uid != user_id:
        raise HTTPException(status_code=403, detail="Invalid internal identity")
    return identity_uid


def get_or_create_user(db: Session, user_id: str) -> UserQuota:
    user = db.query(UserQuota).filter(UserQuota.user_id == user_id).first()
    if not user:
        free_policy = get_tier_policy("free")
        user = UserQuota(
            user_id=user_id,
            tier="free",
            token_balance=free_policy.signup_bonus_tokens,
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
        # 到期/缺到期时间的付费等级统一归一为 free（查询/读写路径一致投影）
        normalized_tier, normalized_exp = normalize_tier(user.tier, user.tier_expires_at)
        if tier_changed(user.tier, user.tier_expires_at, normalized_tier, normalized_exp):
            user.tier = normalized_tier
            user.tier_expires_at = normalized_exp
            db.commit()
    return user


def fulfill_order_idempotent(db: Session, order_no: str, trade_no: str = "") -> bool:
    """幂等履约：用条件 UPDATE 原子认领订单，并发/重复回调只会发放一次。"""
    order = db.query(PaymentOrder).filter(PaymentOrder.order_no == order_no).first()
    if not order:
        return False
    if order.status == "paid":
        return True  # 已履约，直接幂等返回

    sku = PRODUCT_SKUS.get(order.sku_id)
    if not sku:
        order.status = "failed"
        db.commit()
        return False

    user = get_or_create_user(db, order.user_id)
    now = datetime.now(timezone.utc)

    # 原子认领：只有把 pending 成功改成 paid 的那次回调才执行发卡
    claimed = db.execute(
        update(PaymentOrder)
        .where(PaymentOrder.order_no == order_no, PaymentOrder.status == "pending")
        .values(
            status="paid",
            trade_no=trade_no or order.trade_no,
            paid_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        current = db.query(PaymentOrder).filter(PaymentOrder.order_no == order_no).first()
        return bool(current and current.status == "paid")

    try:
        # 1. 原子叠加 Token 额度（不依赖进程内读改写）
        db.execute(
            update(UserQuota)
            .where(UserQuota.user_id == user.user_id)
            .values(
                token_balance=case(
                    (UserQuota.token_balance >= 0, UserQuota.token_balance + sku.grant_tokens),
                    else_=sku.grant_tokens,
                )
            )
            .execution_options(synchronize_session=False)
        )

        # 2. 会员等级状态机：续费顺延、升级保留剩余时长、低等级购买不降级
        if sku.upgrade_tier and sku.tier_days > 0:
            new_tier, new_exp = apply_tier_entitlement(
                user.tier, user.tier_expires_at, sku, now
            )
            user.tier = new_tier
            user.tier_expires_at = new_exp
        db.commit()
    except Exception:
        # 回滚后订单回到 pending，网关重试可再次履约
        db.rollback()
        return False
    return True


# -------------------- 请求模型 --------------------

class CheckRequest(BaseModel):
    user_id: str
    model: Optional[str] = None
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


class ReleaseSlotRequest(BaseModel):
    user_id: str
    lease_id: Optional[str] = None
    request_id: Optional[str] = None  # 兼容别名，等同于 lease_id


class CreateOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str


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


# -------------------- 内部接口 --------------------

@app.post("/internal/check", dependencies=[Depends(verify_internal)])
def internal_check(req: CheckRequest, request: Request, db: Session = Depends(get_db)):
    require_signed_identity(request, req.user_id)
    user = get_or_create_user(db, req.user_id)
    policy = get_tier_policy(user.tier)

    if req.model and not is_model_allowed(user.tier, req.model):
        return {
            "allowed": False,
            "tier": user.tier,
            "balance": user.token_balance,
            "reason": f"当前等级 [{policy.display_name}] 不支持模型 {req.model}，请前往 /vip 升级会员",
        }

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

    result = {"allowed": True, "tier": user.tier, "balance": bal, "reason": "OK"}
    if granted_lease:
        result["lease_id"] = granted_lease
    return result


@app.post("/internal/deduct", dependencies=[Depends(verify_internal)])
def internal_deduct(req: DeductRequest, request: Request, db: Session = Depends(get_db)):
    require_signed_identity(request, req.user_id)
    user = get_or_create_user(db, req.user_id)
    total = req.total_tokens or (req.prompt_tokens + req.completion_tokens)
    try:
        weighted = calc_weighted_tokens(req.model, total)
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

    return {"ok": True, "weighted_deducted": weighted, "remaining_balance": int(user.token_balance)}


@app.post("/internal/release_slot", dependencies=[Depends(verify_internal)])
def internal_release_slot(req: ReleaseSlotRequest, request: Request):
    require_signed_identity(request, req.user_id)
    lease_id = req.lease_id or req.request_id
    released = quota_engine.release_lease(req.user_id, lease_id) if lease_id else False
    return {"ok": True, "released": released}


@app.post("/internal/refresh_slot", dependencies=[Depends(verify_internal)])
def internal_refresh_slot(req: ReleaseSlotRequest, request: Request):
    require_signed_identity(request, req.user_id)
    lease_id = req.lease_id or req.request_id
    refreshed = quota_engine.refresh_lease(req.user_id, lease_id) if lease_id else False
    return {"ok": True, "refreshed": refreshed}


# -------------------- 静态页面与悬浮球脚本 --------------------

@app.get("/vip")
def vip_portal():
    return FileResponse(STATIC_DIR / "vip.html")


@app.get("/vip/widget.js")
def vip_widget_js():
    return FileResponse(STATIC_DIR / "widget.js", media_type="application/javascript")


# -------------------- 用户额度与套餐接口（自动识别原生账号） --------------------

@app.get("/api/vip/skus")
def list_skus():
    return {
        "payment_provider": PAYMENT_PROVIDER,
        "skus": [
            {
                "sku_id": s.sku_id,
                "title": s.title,
                "description": s.description,
                "price_yuan": f"{s.price_fen / 100:.2f}",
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
    def iso_utc(value):
        utc_value = ensure_utc(value)
        return utc_value.isoformat() if utc_value else None

    return {
        "authenticated": True,
        "user_id": user.user_id,
        "tier": user.tier,
        "tier_display": policy.display_name,
        "tier_status": describe_tier_status(user.tier, user.tier_expires_at),
        "token_balance": user.token_balance,
        "total_used_tokens": user.total_used_tokens,
        "max_concurrency": policy.max_concurrency,
        "allowed_models": policy.allowed_models,
        "tier_expires_at": iso_utc(user.tier_expires_at),
        "recent_usage": [
            {
                "model": row.model,
                "prompt_tokens": row.prompt_tokens,
                "completion_tokens": row.completion_tokens,
                "weighted_tokens": row.weighted_tokens,
                "created_at": iso_utc(row.created_at),
            }
            for row in ledgers
        ],
        "recent_orders": [
            {
                "order_no": o.order_no,
                "title": o.title,
                "amount_yuan": f"{o.amount_fen / 100:.2f}",
                "status": o.status,
                "created_at": iso_utc(o.created_at),
            }
            for o in orders
        ],
    }


# -------------------- 支付下单与回调接口 --------------------

@app.post("/api/pay/create")
async def create_order(req: CreateOrderRequest, request: Request, db: Session = Depends(get_db)):
    resolved_uid = resolve_authenticated_user(request)
    if not resolved_uid:
        raise HTTPException(status_code=401, detail="请先登录 DeepTutor 账号")

    sku = PRODUCT_SKUS.get(req.sku_id)
    if not sku:
        raise HTTPException(status_code=400, detail="无效的商品套餐")

    order_no = f"DT{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:8].upper()}"
    order = PaymentOrder(
        order_no=order_no,
        user_id=resolved_uid,
        sku_id=sku.sku_id,
        title=sku.title,
        amount_fen=sku.price_fen,
        provider=PAYMENT_PROVIDER,
        status="pending",
    )
    db.add(order)
    db.commit()

    try:
        pay_info = await create_payment_url(order_no, sku.title, sku.price_fen)
    except Exception as exc:
        order.status = "failed"
        db.commit()
        raise HTTPException(status_code=500, detail=str(exc))

    return {"order_no": order_no, **pay_info}


@app.get("/api/pay/mock_checkout", response_class=HTMLResponse)
def mock_checkout_page(order_no: str, db: Session = Depends(get_db)):
    _ensure_mock_allowed()
    order = db.query(PaymentOrder).filter(PaymentOrder.order_no == order_no).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status == "paid":
        raise HTTPException(status_code=400, detail="订单已支付，请勿重复打开收银台")
    safe_order_no = html_escape(str(order.order_no))
    safe_user_id = html_escape(str(order.user_id))
    safe_title = html_escape(str(order.title))
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8"><title>模拟收银台</title>
<style>body{{font-family:sans-serif;background:#f3f4f6;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;}}
.box{{background:#fff;padding:32px;border-radius:12px;box-shadow:0 4px 20px rgba(0,0,0,0.08);max-width:420px;width:100%;text-align:center;}}
button{{background:#16a34a;color:#fff;border:none;padding:12px 24px;border-radius:8px;font-size:15px;cursor:pointer;margin-top:16px;width:100%;}}
</style></head><body><div class="box">
<h2>本地模拟支付收银台 (Mock)</h2>
<p>订单号：{safe_order_no}</p>
<p>账号：{safe_user_id}</p>
<p>商品：{safe_title}（¥{order.amount_fen/100:.2f}）</p>
<form method="post" action="/api/pay/notify/mock">
  <input type="hidden" name="order_no" value="{safe_order_no}" />
  <button type="submit">模拟支付成功并立即回调发卡</button>
</form>
</div></body></html>"""


@app.post("/api/pay/notify/mock")
async def mock_notify(request: Request, db: Session = Depends(get_db)):
    _ensure_mock_allowed()
    form = await request.form()
    order_no = str(form.get("order_no", ""))
    if not validate_callback_order(db, order_no, "mock"):
        return PlainTextResponse("fail", status_code=400)
    ok = fulfill_order_idempotent(db, order_no, trade_no=f"MOCK-{uuid.uuid4().hex[:8]}")
    if not ok:
        return PlainTextResponse("fail", status_code=400)
    return HTMLResponse(
        '<script>alert("模拟支付成功！额度已实时到账"); location.href="/vip";</script>'
    )


@app.api_route("/api/pay/notify/epay", methods=["GET", "POST"])
async def epay_notify(request: Request, db: Session = Depends(get_db)):
    params = dict(request.query_params)
    if request.method == "POST":
        form = await request.form()
        params.update({k: str(v) for k, v in form.items()})

    if not verify_epay_callback(params):
        return PlainTextResponse("fail", status_code=400)
    if params.get("trade_status") != "TRADE_SUCCESS":
        return PlainTextResponse("fail", status_code=400)

    out_trade_no = str(params.get("out_trade_no", ""))
    # 先完成金额/商户号/通道校验，再做幂等履约（已 paid 订单同样必须校验通过）
    if not validate_callback_order(
        db,
        out_trade_no,
        "epay",
        amount_value=params.get("money"),
        merchant_id=params.get("pid"),
        expected_merchant_id=EPAY_PID,
    ):
        return PlainTextResponse("fail", status_code=400)

    trade_no = str(params.get("trade_no", ""))
    if fulfill_order_idempotent(db, out_trade_no, trade_no=trade_no):
        return PlainTextResponse("success")
    return PlainTextResponse("fail", status_code=400)


@app.post("/api/pay/notify/xunhu")
async def xunhu_notify(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    params = {k: str(v) for k, v in form.items()}

    if not verify_xunhu_callback(params):
        return PlainTextResponse("fail", status_code=400)
    if params.get("status") != "OD":
        return PlainTextResponse("fail", status_code=400)

    order_no = str(params.get("trade_order_id", ""))
    if not validate_callback_order(
        db,
        order_no,
        "xunhu",
        amount_value=params.get("total_fee"),
        merchant_id=params.get("appid"),
        expected_merchant_id=XUNHU_APPID,
    ):
        return PlainTextResponse("fail", status_code=400)

    trade_no = str(params.get("transaction_id", ""))
    if fulfill_order_idempotent(db, order_no, trade_no=trade_no):
        return PlainTextResponse("success")
    return PlainTextResponse("fail", status_code=400)


# -------------------- 管理员接口 --------------------

@app.post("/api/admin/set_tier", dependencies=[Depends(verify_admin)])
def admin_set_tier(req: SetTierRequest, db: Session = Depends(get_db)):
    if req.tier not in TIER_POLICIES:
        raise HTTPException(status_code=400, detail=f"Unknown tier: {req.tier}")
    if req.tier != "free" and req.days <= 0:
        raise HTTPException(status_code=400, detail="付费会员必须设置大于 0 天的有效期")
    user = get_or_create_user(db, req.user_id)
    now = datetime.now(timezone.utc)
    user.tier = req.tier
    user.tier_expires_at = (
        now + timedelta(days=req.days) if req.tier != "free" else None
    )
    db.commit()
    if req.grant_tokens > 0:
        db.execute(
            update(UserQuota)
            .where(UserQuota.user_id == user.user_id)
            .values(token_balance=UserQuota.token_balance + req.grant_tokens)
            .execution_options(synchronize_session=False)
        )
        db.commit()
    db.refresh(user)
    return {
        "ok": True,
        "user_id": user.user_id,
        "tier": user.tier,
        "tier_expires_at": ensure_utc(user.tier_expires_at).isoformat() if user.tier_expires_at else None,
        "granted_tokens": req.grant_tokens,
        "token_balance": user.token_balance,
    }


@app.post("/api/admin/topup", dependencies=[Depends(verify_admin)])
def admin_topup(req: TopupRequest, db: Session = Depends(get_db)):
    user = get_or_create_user(db, req.user_id)
    db.execute(
        update(UserQuota)
        .where(UserQuota.user_id == user.user_id)
        .values(token_balance=UserQuota.token_balance + req.tokens)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    db.refresh(user)
    return {"ok": True, "user_id": user.user_id, "token_balance": user.token_balance}
