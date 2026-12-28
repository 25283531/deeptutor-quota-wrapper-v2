"""批N1 自助注册（邀请制）+ 注册赠送。

口径（D1-D3 按推荐拍板）：保留 Access 邀请制先行（本模块再叠邀请码）、
赠送 SIGNUP_BONUS_TOKENS（默认 5 万）+ 30 天有效期 + 邮箱验证后发放、
自建图形验证码 + 限流。开关 REGISTRATION_ENABLED 默认关；开启时配置
不全（邀请码/上游建号凭据/SMTP）启动拒绝（fail-closed，见 config）。

流程：验证码+邀请码+限流 → 上游建号（密码不落库不记日志）→ 记录
pending_verification 并发验证邮件 → 验证链接 → 赠送走 entitlement
事件 + token ledger 入账（可审计、带过期、过期回收未用部分）。
赠送池：单日/总盘上限，超限进 bonus_pending 人工补发；kill switch：
env / 管理员开关 / 单小时注册量异常自动触发，三者任一即关注册入口。
"""

import hashlib
import hmac
import re
import secrets
import smtplib
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Optional, Tuple

from sqlalchemy.orm import Session

from . import config as cfg
from .database import (
    EntitlementEvent,
    RegistrationControl,
    RegistrationRecord,
    TokenLedger,
    UserQuota,
)
from .membership import ensure_utc

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,}$")
_CAPTCHA_TTL = 300
_captchas: dict = {}
_captcha_lock = threading.Lock()


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def valid_email(email: str) -> bool:
    return bool(EMAIL_RE.match(email)) and len(email) <= 254


def invite_code_ok(code: str) -> bool:
    code = (code or "").strip()
    if not code:
        return False
    return any(
        hmac.compare_digest(code, item) for item in cfg.REGISTRATION_INVITE_CODES
    )


def new_captcha() -> Tuple[str, str]:
    """自建图形验证码：返回 (captcha_id, svg)。答案只存哈希、一次性、5 分钟过期。"""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    answer = "".join(secrets.choice(alphabet) for _ in range(5))
    cid = secrets.token_urlsafe(16)
    now = time.monotonic()
    with _captcha_lock:
        for key in [k for k, v in _captchas.items() if v[1] < now]:
            _captchas.pop(key, None)
        _captchas[cid] = (_hash(answer), now + _CAPTCHA_TTL)
    chars = "".join(
        f'<text x="{12 + i * 26}" y="{30 + (i % 2) * 6}" font-size="24" '
        f'font-family="monospace" fill="#334" transform="rotate({-8 + i * 4} '
        f'{12 + i * 26} 30)">{ch}</text>'
        for i, ch in enumerate(answer)
    )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="150" height="48">'
        '<rect width="150" height="48" fill="#eef1f4"/>'
        f"{chars}</svg>"
    )
    return cid, svg


def captcha_ok(cid: str, answer: str) -> bool:
    with _captcha_lock:
        item = _captchas.pop((cid or "").strip(), None)
    if not item or item[1] < time.monotonic():
        return False
    return hmac.compare_digest(item[0], _hash((answer or "").strip().upper()))


def kill_switch_active(db: Session) -> bool:
    if cfg.REGISTRATION_KILL_SWITCH:
        return True
    row = db.query(RegistrationControl).filter(RegistrationControl.id == 1).first()
    return bool(row and row.killed)


def set_kill_switch(db: Session, killed: bool, reason: str = "") -> None:
    row = db.query(RegistrationControl).filter(RegistrationControl.id == 1).first()
    if row is None:
        row = RegistrationControl(id=1)
        db.add(row)
    row.killed = killed
    row.reason = (reason or "")[:255] or None
    row.updated_at = datetime.now(timezone.utc)


def recent_registration_count(db: Session, hours: int = 1) -> int:
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    return (
        db.query(RegistrationRecord.id)
        .filter(RegistrationRecord.created_at >= since)
        .count()
    )


def bonus_pool_allows(db: Session, amount: int, now: Optional[datetime] = None) -> bool:
    """赠送池：单日上限 + 总盘上限（0=不限总盘）。已发放量以记录为准。"""
    if amount <= 0:
        return True
    now = ensure_utc(now) or datetime.now(timezone.utc)
    granted = db.query(RegistrationRecord).filter(
        RegistrationRecord.bonus_granted_at.isnot(None)
    )
    total = sum(r.bonus_tokens or 0 for r in granted.all())
    if cfg.SIGNUP_BONUS_TOTAL_CAP_TOKENS and total + amount > cfg.SIGNUP_BONUS_TOTAL_CAP_TOKENS:
        return False
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today = sum(
        r.bonus_tokens or 0
        for r in granted.filter(RegistrationRecord.bonus_granted_at >= day_start).all()
    )
    return today + amount <= cfg.SIGNUP_BONUS_DAILY_CAP_TOKENS


def create_upstream_user(email: str, password: str) -> str:
    """调 DeepTutor 管理员服务账号建号，返回 uid。契约须开启前实测核对。

    POST {DEEPTUTOR_INTERNAL_URL}/api/auth/users，Bearer 管理员令牌；
    409/已存在抛 UpstreamExists（不发赠送，防冒领存量账号）；
    其他失败抛 RuntimeError（fail-closed，不留半成品赠送记录）。
    密码只透传上游，不落库、不记日志。
    """
    import httpx

    url = cfg.DEEPTUTOR_INTERNAL_URL.rstrip("/") + "/api/auth/users"
    headers = {"Authorization": f"Bearer {cfg.DEEPTUTOR_ADMIN_TOKEN}"}
    try:
        resp = httpx.post(
            url,
            json={"email": email, "username": email, "password": password},
            headers=headers,
            timeout=10.0,
        )
    except Exception as exc:  # 网络不可达：明确报错，不建半成品
        raise RuntimeError("upstream unreachable") from exc
    if resp.status_code == 409:
        raise UpstreamExists(email)
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"upstream create failed: {resp.status_code}")
    try:
        data = resp.json()
    except Exception:
        data = {}
    uid = ""
    if isinstance(data, dict):
        for key in ("uid", "id", "user_id"):
            if data.get(key):
                uid = str(data[key])
                break
        user = data.get("user")
        if not uid and isinstance(user, dict):
            for key in ("uid", "id", "user_id"):
                if user.get(key):
                    uid = str(user[key])
                    break
    if not uid:
        raise RuntimeError("upstream create returned no uid")
    return uid


class UpstreamExists(Exception):
    pass


def send_verification_email(email: str, token: str) -> None:
    """SMTP 发验证链接；失败抛错由调用方登记（记录保留可重发）。"""
    link = f"{cfg.PUBLIC_BASE_URL.rstrip('/')}/api/register/verify?token={token}"
    msg = EmailMessage()
    msg["Subject"] = "验证你的邮箱"
    msg["From"] = cfg.SMTP_FROM
    msg["To"] = email
    msg.set_content(
        f"点击链接完成邮箱验证并领取注册赠送（24 小时内有效）：\n{link}\n"
        "如非本人注册请忽略。"
    )
    with smtplib.SMTP(cfg.SMTP_HOST, cfg.SMTP_PORT, timeout=10) as smtp:
        if cfg.SMTP_STARTTLS:
            smtp.starttls()
        if cfg.SMTP_USERNAME:
            smtp.login(cfg.SMTP_USERNAME, cfg.SMTP_PASSWORD)
        smtp.send_message(msg)


def grant_signup_bonus(db: Session, record: RegistrationRecord) -> bool:
    """赠送入账：entitlement 事件（带过期）+ ledger + 余额。不提交事务。

    幂等：bonus_granted_at 已有值直接返回 True；池子超限返回 False
    （调用方置 bonus_pending）。source_key 唯一防并发双发。
    """
    if record.bonus_granted_at is not None:
        return True
    amount = int(record.bonus_tokens or 0)
    now = datetime.now(timezone.utc)
    if amount > 0 and not bonus_pool_allows(db, amount, now):
        return False
    user = db.query(UserQuota).filter(UserQuota.user_id == record.user_id).first()
    if user is None:
        user = UserQuota(
            user_id=record.user_id, tier="free", token_balance=0, total_used_tokens=0
        )
        db.add(user)
        db.flush()
    expires = now + timedelta(days=cfg.SIGNUP_BONUS_EXPIRE_DAYS)
    record.bonus_expires_at = expires
    record.bonus_granted_at = now
    record.status = "active"
    if amount > 0:
        user.token_balance = max(0, int(user.token_balance or 0)) + amount
        db.add(
            EntitlementEvent(
                user_id=record.user_id,
                event_type="signup_bonus",
                tier="free",
                tier_days=cfg.SIGNUP_BONUS_EXPIRE_DAYS,
                grant_tokens=amount,
                starts_at=now,
                expires_at=expires,
                status="active",
                source_key=f"signup-bonus:{record.id}",
                detail="registration bonus",
                created_at=now,
            )
        )
        db.add(
            TokenLedger(
                user_id=record.user_id,
                model="signup_bonus",
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=amount,
                weighted_tokens=amount,
                request_id=f"signup-bonus:{record.id}",
                entry_type="signup_bonus",
            )
        )
    return True


def expire_signup_bonuses(db: Session, user: UserQuota) -> int:
    """过期回收未用赠送：扣 min(余额, 赠送额) 不为负，写 ledger 留痕。

    已消耗部分不追扣（余额已低则少扣）；事件标 expired 防重复回收。
    不提交事务，返回回收量。
    """
    now = datetime.now(timezone.utc)
    events = (
        db.query(EntitlementEvent)
        .filter(
            EntitlementEvent.user_id == user.user_id,
            EntitlementEvent.event_type == "signup_bonus",
            EntitlementEvent.status == "active",
            EntitlementEvent.expires_at.isnot(None),
            EntitlementEvent.expires_at <= now,
        )
        .all()
    )
    clawed_total = 0
    for event in events:
        claw = min(max(0, int(user.token_balance or 0)), int(event.grant_tokens or 0))
        user.token_balance = max(0, int(user.token_balance or 0)) - claw
        event.status = "expired"
        clawed_total += claw
        if claw > 0:
            db.add(
                TokenLedger(
                    user_id=user.user_id,
                    model="signup_bonus_expire",
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=-claw,
                    weighted_tokens=-claw,
                    request_id=f"signup-bonus-expire:{event.id}",
                    entry_type="signup_bonus_expire",
                )
            )
    return clawed_total
