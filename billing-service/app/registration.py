"""批N1 自助注册（邀请制）+ 注册赠送。

口径（D1-D3 按推荐拍板）：保留 Access 邀请制先行（本模块再叠邀请码）、
赠送 SIGNUP_BONUS_TOKENS（默认 5 万）+ 30 天有效期 + 邮箱验证后发放、
自建图形验证码 + 限流。开关 REGISTRATION_ENABLED 默认关；开启时配置
不全（邀请码/上游建号凭据/SMTP）启动拒绝（fail-closed，见 config）。

流程：验证码+邀请码+限流 → 上游建号（密码不落库不记日志）→ 记录
pending_verification 并发验证邮件 → 验证链接 → 赠送走 entitlement
事件 + token ledger 入账（可审计、带过期、过期回收未用部分）。
赠送池：单日上限 + 总盘 500 万硬上限，原子发放（控制行锁串行化
池子校验与入账，防并发超发），超限进 bonus_pending 人工补发；kill
switch：env / 管理员开关 / 单小时注册量异常自动触发，三者任一即关
注册入口，且 verify 不消费 token、bonus_pending 补偿同步禁用。
开启注册另有真实 IP 硬门槛（config REGISTRATION_REAL_IP_VERIFIED）。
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

# 5x7 点阵字模（验证码非明文：SVG 只含像素矩形，无 <text>、无答案字符，
# 爬虫读 DOM 拿不到答案；字母表已剔除易混 I/O/0/1）
_CAPTCHA_FONT = {
    "A": ("01110","10001","10001","11111","10001","10001","10001"),
    "B": ("11110","10001","10001","11110","10001","10001","11110"),
    "C": ("01110","10001","10000","10000","10000","10001","01110"),
    "D": ("11100","10010","10001","10001","10001","10010","11100"),
    "E": ("11111","10000","10000","11110","10000","10000","11111"),
    "F": ("11111","10000","10000","11110","10000","10000","10000"),
    "G": ("01110","10001","10000","10111","10001","10001","01111"),
    "H": ("10001","10001","10001","11111","10001","10001","10001"),
    "J": ("00111","00010","00010","00010","00010","10010","01100"),
    "K": ("10001","10010","10100","11000","10100","10010","10001"),
    "L": ("10000","10000","10000","10000","10000","10000","11111"),
    "M": ("10001","11011","10101","10101","10001","10001","10001"),
    "N": ("10001","11001","10101","10011","10001","10001","10001"),
    "P": ("11110","10001","10001","11110","10000","10000","10000"),
    "Q": ("01110","10001","10001","10001","10101","10010","01101"),
    "R": ("11110","10001","10001","11110","10100","10010","10001"),
    "S": ("01111","10000","10000","01110","00001","00001","11110"),
    "T": ("11111","00100","00100","00100","00100","00100","00100"),
    "U": ("10001","10001","10001","10001","10001","10001","01110"),
    "V": ("10001","10001","10001","10001","10001","01010","00100"),
    "W": ("10001","10001","10001","10101","10101","10101","01010"),
    "X": ("10001","01010","00100","00100","00100","01010","10001"),
    "Y": ("10001","01010","00100","00100","00100","00100","00100"),
    "Z": ("11111","00001","00010","00100","01000","10000","11111"),
    "2": ("01110","10001","00001","00110","01000","10000","11111"),
    "3": ("11111","00010","00100","00010","00001","10001","01110"),
    "4": ("00010","00110","01010","10010","11111","00010","00010"),
    "5": ("11111","10000","11110","00001","00001","10001","01110"),
    "6": ("00110","01000","10000","11110","10001","10001","01110"),
    "7": ("11111","00001","00010","00100","01000","01000","01000"),
    "8": ("01110","10001","10001","01110","10001","10001","01110"),
    "9": ("01110","10001","10001","01111","00001","00010","01100"),
}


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
    """自建图形验证码：返回 (captcha_id, svg)。答案只存哈希、一次性、
    5 分钟过期；SVG 为点阵像素矩形+噪线，不含明文字符。"""
    alphabet = "".join(sorted(_CAPTCHA_FONT))
    answer = "".join(secrets.choice(alphabet) for _ in range(5))
    cid = secrets.token_urlsafe(16)
    now = time.monotonic()
    with _captcha_lock:
        for key in [k for k, v in _captchas.items() if v[1] < now]:
            _captchas.pop(key, None)
        _captchas[cid] = (_hash(answer), now + _CAPTCHA_TTL)
    px = 3
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="170" height="52">',
             '<rect width="170" height="52" fill="#eef1f4"/>']
    for i, ch in enumerate(answer):
        ox = 10 + i * 32 + secrets.randbelow(5) - 2
        oy = 10 + secrets.randbelow(5) - 2
        for row, line in enumerate(_CAPTCHA_FONT[ch]):
            for col, bit in enumerate(line):
                if bit == "1":
                    parts.append(
                        f'<rect x="{ox + col * px}" y="{oy + row * px}" '
                        f'width="{px}" height="{px}" fill="#334"/>'
                    )
    for _ in range(4):  # 噪线
        x1, y1 = secrets.randbelow(170), secrets.randbelow(52)
        x2, y2 = secrets.randbelow(170), secrets.randbelow(52)
        parts.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" '
                     'stroke="#9aa7b4" stroke-width="1"/>')
    parts.append("</svg>")
    return cid, "".join(parts)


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
    """赠送池：单日上限 + 总盘 500 万硬上限。已发放量以记录 SQL 聚合为准。
    调用方 grant_signup_bonus 先锁控制行再调用本函数（原子性见彼处）。"""
    if amount <= 0:
        return True
    from sqlalchemy import func

    now = ensure_utc(now) or datetime.now(timezone.utc)
    total = (
        db.query(func.coalesce(func.sum(RegistrationRecord.bonus_tokens), 0))
        .filter(RegistrationRecord.bonus_granted_at.isnot(None))
        .scalar()
    )
    if int(total or 0) + amount > cfg.SIGNUP_BONUS_TOTAL_CAP_TOKENS:
        return False
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today = (
        db.query(func.coalesce(func.sum(RegistrationRecord.bonus_tokens), 0))
        .filter(
            RegistrationRecord.bonus_granted_at.isnot(None),
            RegistrationRecord.bonus_granted_at >= day_start,
        )
        .scalar()
    )
    return int(today or 0) + amount <= cfg.SIGNUP_BONUS_DAILY_CAP_TOKENS


def _lock_bonus_pool(db: Session) -> None:
    """赠送池原子锁：锁 RegistrationControl 单行至调用方 commit。

    PG 用 SELECT ... FOR UPDATE；SQLite 更新该行取写锁（busy_timeout
    等待，写锁持有到事务结束）。锁内重查池子+同记录已发放状态，
    防并发超发与同记录双发。控制行由 migrate_db 播种；缺失时补建。
    """
    from sqlalchemy import update as sa_update

    now = datetime.now(timezone.utc)
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        row = (
            db.query(RegistrationControl)
            .filter(RegistrationControl.id == 1)
            .with_for_update()
            .first()
        )
        if row is None:
            db.add(RegistrationControl(id=1, killed=False, updated_at=now))
            db.flush()
            row = (
                db.query(RegistrationControl)
                .filter(RegistrationControl.id == 1)
                .with_for_update()
                .first()
            )
        if row is not None:
            row.updated_at = now
    else:
        result = db.execute(
            sa_update(RegistrationControl)
            .where(RegistrationControl.id == 1)
            .values(updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 0:
            db.add(RegistrationControl(id=1, killed=False, updated_at=now))
            db.flush()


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


def lookup_upstream_user(email: str) -> str:
    """按邮箱查上游既有账号 uid（上游孤儿恢复：建号成功但本地未落 uid
    时凭预登记记录绑定）。契约同建号，开启前须服务器实测核对；
    查不到/失败抛 RuntimeError，记录置 orphan 人工对账，不猜 uid。"""
    import httpx

    url = cfg.DEEPTUTOR_INTERNAL_URL.rstrip("/") + "/api/auth/users"
    headers = {"Authorization": f"Bearer {cfg.DEEPTUTOR_ADMIN_TOKEN}"}
    try:
        resp = httpx.get(url, params={"email": email}, headers=headers, timeout=10.0)
    except Exception as exc:
        raise RuntimeError("upstream lookup unreachable") from exc
    if resp.status_code != 200:
        raise RuntimeError(f"upstream lookup failed: {resp.status_code}")
    try:
        data = resp.json()
    except Exception:
        data = None
    candidates = []
    if isinstance(data, list):
        candidates = data
    elif isinstance(data, dict):
        for key in ("users", "items", "data"):
            if isinstance(data.get(key), list):
                candidates = data[key]
                break
        else:
            candidates = [data.get("user") or data]
    for item in candidates:
        if not isinstance(item, dict):
            continue
        if normalize_email(str(item.get("email") or item.get("username") or "")) != email:
            continue
        for key in ("uid", "id", "user_id"):
            if item.get(key):
                return str(item[key])
    raise RuntimeError("upstream lookup found no matching user")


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
    （调用方置 bonus_pending）。池子校验与入账在控制行锁内原子完成，
    source_key/ledger 唯一约束为第二道防线。
    """
    if record.bonus_granted_at is not None:
        return True
    amount = int(record.bonus_tokens or 0)
    now = datetime.now(timezone.utc)
    # 原子性：先锁池子控制行（持有到调用方 commit），锁内重查同记录
    # 已发放（并发 verify/retry 双发防线）与池子余量（并发超发防线）
    _lock_bonus_pool(db)
    granted_at = (
        db.query(RegistrationRecord.bonus_granted_at)
        .filter(RegistrationRecord.id == record.id)
        .scalar()
    )
    if granted_at is not None:
        record.bonus_granted_at = granted_at
        record.status = "active"
        return True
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


def _bonus_remaining_at_expiry(db: Session, user_id: str, target) -> int:
    """过期分账：按时间线模拟赠送桶，usage 先扣最早到期的赠送桶（FIFO），
    付费/其他入账不进赠送桶。返回 target 桶在到期时点的剩余量——
    已消耗的赠送不追扣，之后买入的付费额度不被误扣。"""
    grants = (
        db.query(EntitlementEvent)
        .filter(
            EntitlementEvent.user_id == user_id,
            EntitlementEvent.event_type == "signup_bonus",
        )
        .order_by(EntitlementEvent.starts_at, EntitlementEvent.id)
        .all()
    )
    usages = (
        db.query(TokenLedger)
        .filter(
            TokenLedger.user_id == user_id,
            TokenLedger.entry_type == "usage",
            TokenLedger.weighted_tokens > 0,
        )
        .order_by(TokenLedger.created_at, TokenLedger.id)
        .all()
    )
    target_expiry = ensure_utc(target.expires_at)
    buckets = []  # [expires_at, remaining, event_id]
    timeline = []
    for g in grants:
        timeline.append((ensure_utc(g.starts_at) or ensure_utc(g.created_at), 0, g))
    for u in usages:
        timeline.append((ensure_utc(u.created_at), 1, u))
    timeline.sort(key=lambda item: (item[0] or target_expiry, item[1]))
    for when, kind, obj in timeline:
        if when is not None and target_expiry is not None and when > target_expiry:
            break  # 到期时点之后的使用不消耗已到期桶
        if kind == 0:
            buckets.append([ensure_utc(obj.expires_at), int(obj.grant_tokens or 0), obj.id])
            buckets.sort(key=lambda b: (b[0] is None, b[0]))
        else:
            left = int(obj.weighted_tokens or 0)
            for bucket in buckets:
                if left <= 0:
                    break
                if bucket[0] is not None and when is not None and bucket[0] < when:
                    continue  # 已到期桶不再被后续使用消耗
                take = min(bucket[1], left)
                bucket[1] -= take
                left -= take
    for _exp, remaining, event_id in buckets:
        if event_id == target.id:
            return max(0, remaining)
    return max(0, int(target.grant_tokens or 0))


def expire_signup_bonuses(db: Session, user: UserQuota) -> int:
    """过期回收未用赠送（分账）：只扣赠送桶到期剩余（FIFO 扣减 usage
    后），且不超过当前余额、不为负；付费额度不误扣。事件标 expired
    防重复回收。不提交事务，返回回收量；回收 0 时事件状态仍变更，
    调用方须按 db.dirty 提交。"""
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
        .order_by(EntitlementEvent.expires_at, EntitlementEvent.id)
        .all()
    )
    clawed_total = 0
    for event in events:
        remaining = _bonus_remaining_at_expiry(db, user.user_id, event)
        claw = min(max(0, int(user.token_balance or 0)), remaining)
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
