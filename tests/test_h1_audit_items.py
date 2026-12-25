"""H1 并入审计项：TTL 放宽/L-17、H-2 debt_tokens、M-6 回调时间窗、
M-7 订单号熵、M-11 管理员审计、L-3 已退款回调止重试、L-7 日志脱敏、
L-12 配置报错可操作、M-4 死信挂卷。全部 mock/沙箱，无真实支付。"""

import asyncio
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text

from app import config as cfg
from app import main
from app.database import (
    AuditLog, PaymentOrder, TokenLedger, UserQuota, migrate_db,
)
from tests.helpers import (
    ROOT, jwt_headers, load_quota_callback, make_request, signed_epay_params,
    signed_xunhu_params,
)


def _paid_order(session, no, uid, grant=1_200_000, amount=1990):
    order = PaymentOrder(
        order_no=no, user_id=uid, sku_id="pro_monthly", title="测试商品",
        amount_fen=amount, provider="mock", status="paid",
        pricing_version="v1", grant_tokens=grant,
        snapshot_tier="pro", snapshot_tier_days=30,
        late_payment_status="none", callback_count=1,
    )
    session.add(order)
    session.commit()
    return order


def _user(session, uid, balance, debt=0):
    row = UserQuota(user_id=uid, tier="pro", token_balance=balance,
                    debt_tokens=debt)
    session.add(row)
    session.commit()
    return row


def _admin_req():
    return make_request(method="POST", path="/api/admin/x",
                        headers={"x-forwarded-for": "203.0.113.9"})


# ---------- TTL 放宽 + L-17 ----------

def test_order_ttl_default_relaxed_to_120():
    assert cfg.ORDER_TTL_MINUTES == 120
    env = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "ORDER_TTL_MINUTES=120" in env
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "ORDER_TTL_MINUTES:-120" in compose
    # 前端倒计时以服务端 expire_at 为准、过期提示重新下单（L-17）
    vip = (ROOT / "billing-service/app/static/vip.js").read_text(encoding="utf-8")
    assert "orderExpiryHint" in vip and "已过期，请重新下单" in vip
    assert "分钟后过期" in vip


def test_resume_expired_order_prompts_reorder(db_env):
    session = db_env.session
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    session.add(PaymentOrder(
        order_no="TTL-EXP", user_id="u-ttl", sku_id="pro_monthly", title="t",
        amount_fen=1990, provider="mock", status="pending", expire_at=past,
        late_payment_status="none", callback_count=0))
    session.commit()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(main.resume_order(
            main.ResumeOrderRequest(order_no="TTL-EXP"),
            make_request(path="/api/pay/resume", method="POST",
                         headers=jwt_headers("u-ttl")),
            db=session))
    assert exc.value.status_code == 400 and "重新下单" in exc.value.detail


# ---------- H-2 debt_tokens ----------

def test_refund_consumed_tokens_accrue_debt_and_next_grant_offsets(db_env):
    session = db_env.session
    # 余额只剩 20 万（已消耗 100 万）：全额退款实际回收 20 万，差额 100 万记 debt
    _user(session, "u-debt", balance=200_000)
    _paid_order(session, "D-1", "u-debt")
    out = main.admin_refund_order(
        "D-1", main.RefundRequest(reason="test"), _admin_req(), db=session)
    assert out["actual_clawback_tokens"] == 200_000
    assert out["debt_tokens_increment"] == 1_000_000
    assert out["debt_tokens"] == 1_000_000 and out["token_balance"] == 0
    accrual = session.query(TokenLedger).filter_by(
        entry_type="debt_accrual", order_no="D-1").first()
    assert accrual and accrual.total_tokens == 1_000_000

    # 新购履约 120 万：先抵扣 debt 100 万，净入账 20 万
    session.add(PaymentOrder(
        order_no="D-2", user_id="u-debt", sku_id="pro_monthly", title="t",
        amount_fen=1990, provider="mock", status="pending",
        pricing_version="v1", grant_tokens=1_200_000,
        snapshot_tier="pro", snapshot_tier_days=30,
        late_payment_status="none", callback_count=0))
    session.commit()
    assert main.fulfill_order_idempotent(session, "D-2") is True
    session.expire_all()
    user = session.query(UserQuota).filter_by(user_id="u-debt").first()
    assert user.debt_tokens == 0 and user.token_balance == 200_000
    offset = session.query(TokenLedger).filter_by(
        entry_type="debt_offset", order_no="D-2").first()
    assert offset and offset.weighted_tokens == -1_000_000
    audit = session.query(AuditLog).filter_by(
        action="order.paid", target="D-2").first()
    assert audit and "debt_offset=1000000" in audit.detail


def test_admin_grant_offsets_debt_and_waive(db_env):
    session = db_env.session
    _user(session, "u-waive", balance=0, debt=300_000)
    # 管理员 topup 50 万：抵扣 30 万 debt，净入账 20 万
    out = main.admin_topup(
        main.TopupRequest(user_id="u-waive", tokens=500_000),
        _admin_req(), db=session)
    assert out["debt_offset_tokens"] == 300_000
    assert out["net_granted_tokens"] == 200_000 and out["debt_tokens"] == 0
    assert out["token_balance"] == 200_000

    # 豁免：部分 + 全部 + 超额拒绝 + 审计（M-11）
    session.execute(text(
        "UPDATE user_quotas SET debt_tokens=120000 WHERE user_id='u-waive'"))
    session.commit()
    out = main.admin_waive_debt(
        "u-waive", main.DebtWaiveRequest(amount_tokens=20_000, reason="客服"),
        _admin_req(), db=session)
    assert out["waived_tokens"] == 20_000 and out["debt_tokens"] == 100_000
    with pytest.raises(HTTPException) as exc:
        main.admin_waive_debt(
            "u-waive", main.DebtWaiveRequest(amount_tokens=100_001),
            _admin_req(), db=session)
    assert exc.value.status_code == 400
    out = main.admin_waive_debt(
        "u-waive", main.DebtWaiveRequest(reason="全免"), _admin_req(), db=session)
    assert out["waived_tokens"] == 100_000 and out["debt_tokens"] == 0
    logs = session.query(AuditLog).filter_by(action="admin.debt_waive").all()
    assert len(logs) == 2
    waive_rows = session.query(TokenLedger).filter_by(entry_type="debt_waive").all()
    assert sum(-r.weighted_tokens for r in waive_rows) == 120_000


def test_debt_tokens_migration_idempotent(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path/'old.db'}", future=True)
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE user_quotas (user_id VARCHAR(128) PRIMARY KEY, "
            "tier VARCHAR(32), token_balance INTEGER, total_used_tokens INTEGER, "
            "tier_expires_at DATETIME, created_at DATETIME, updated_at DATETIME)"))
        conn.execute(text(
            "INSERT INTO user_quotas VALUES ('u-old','free',100,0,NULL,"
            "'2026-01-01','2026-01-01')"))
    migrate_db(engine)
    migrate_db(engine)
    with engine.begin() as conn:
        row = conn.execute(text(
            "SELECT debt_tokens FROM user_quotas WHERE user_id='u-old'")).fetchone()
    assert row[0] == 0


# ---------- M-6 回调时间窗 ----------

def test_callback_timestamp_window(db_env):
    session = db_env.session
    now = int(time.time())
    assert main.callback_timestamp_within_window({}) is True  # 无时间字段放行
    assert main.callback_timestamp_within_window({"timestamp": str(now)}) is True
    assert main.callback_timestamp_within_window(
        {"timestamp": str(now - cfg.PAYMENT_CALLBACK_WINDOW_SECONDS - 60)}) is False
    assert main.callback_timestamp_within_window({"timestamp": "garbage"}) is False

    # 无时区字符串按 Asia/Shanghai 解析：当前北京时间在窗内，
    # 8 小时前北京时间超窗拒绝（旧按 UTC 解析会把当前北京时间误拒）
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    bj = datetime.now(ZoneInfo("Asia/Shanghai"))
    assert main.callback_timestamp_within_window(
        {"timestamp": bj.strftime("%Y-%m-%d %H:%M:%S")}) is True
    assert main.callback_timestamp_within_window(
        {"timestamp": (bj - timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")}) is False
    # 带 +08:00 时区按其时区解析
    assert main.callback_timestamp_within_window(
        {"timestamp": bj.strftime("%Y-%m-%dT%H:%M:%S+08:00")}) is True

    # 虎皮椒回调带旧 time（签名有效）→ 时间窗拒绝 + 审计
    session.add(PaymentOrder(
        order_no="M6-1", user_id="u-m6", sku_id="max_monthly", title="t",
        amount_fen=9900, provider="xunhu", status="pending",
        pricing_version="v1", grant_tokens=8_000_000,
        snapshot_tier="max", snapshot_tier_days=30,
        late_payment_status="none", callback_count=0))
    session.commit()
    params = signed_xunhu_params("M6-1", total_fee="99.00")
    params["time"] = str(now - 7200)
    from app import payment as _p
    params["hash"] = _p.sign_xunhu(params, cfg.XUNHU_APPSECRET)
    resp = asyncio.run(main.xunhu_notify(
        make_request(path="/api/pay/notify/xunhu", method="POST", form=params),
        db=session))
    assert resp.status_code == 400
    log = session.query(AuditLog).filter_by(
        action="pay.callback_rejected", target="M6-1").first()
    assert log and "callback_timestamp_out_of_window" in log.detail


# ---------- M-7 订单号熵 / L-3 / L-7 / L-12 ----------

def test_order_no_entropy_and_amount_format(db_env):
    session = db_env.session
    out = asyncio.run(main.create_order(
        main.CreateOrderRequest(sku_id="pack_500k"),
        make_request(path="/api/pay/create", method="POST",
                     headers=jwt_headers("u-ent")),
        db=session))
    # DT + 14 位时间 + 16 位十六进制随机（64bit）
    assert re.fullmatch(r"DT\d{14}[0-9A-F]{16}", out["order_no"])
    assert main.fen_to_yuan(1990) == "19.90"
    assert main.fen_to_yuan(5) == "0.05" and main.fen_to_yuan(0) == "0.00"
    assert main.fen_to_yuan(123456) == "1234.56"


def test_audit_detail_redaction():
    detail = main._redact_detail(
        "trade_no=202612251234567890 sign=abcdef123456 token=xyz "
        "refund_trade_no=RF-99887766 amount_fen=1990")
    assert "202612251234567890" not in detail and "202***890" in detail
    assert "abcdef123456" not in detail and "sign=***" in detail
    assert "token=***" in detail and "RF-***766" in detail
    assert "amount_fen=1990" in detail


def test_config_errors_actionable(monkeypatch):
    monkeypatch.setattr(cfg, "ORDER_TTL_MINUTES", 99999)
    with pytest.raises(RuntimeError) as exc:
        cfg.validate_runtime_config()
    msg = str(exc.value)
    assert "ORDER_TTL_MINUTES=99999" in msg and ".env" in msg
    monkeypatch.setattr(cfg, "ORDER_TTL_MINUTES", 120)
    monkeypatch.setattr(cfg, "PAYMENT_CALLBACK_WINDOW_SECONDS", 10)
    with pytest.raises(RuntimeError) as exc:
        cfg.validate_runtime_config()
    assert "PAYMENT_CALLBACK_WINDOW_SECONDS=10" in str(exc.value)


# ---------- M-4 死信挂卷 ----------

def test_dead_letter_on_persistent_volume(monkeypatch, tmp_path):
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "${DATA_ROOT:-./data}/litellm:/data/litellm" in compose
    assert "/data/litellm/dt_deduct_dead_letter.jsonl" in compose
    assert "/tmp/dt_deduct_dead_letter" not in compose
    env = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "DEDUCT_DEAD_LETTER_PATH=/data/litellm/" in env

    class _Fake:
        pass

    module = load_quota_callback(monkeypatch, _Fake)
    assert module.DEDUCT_DEAD_LETTER_PATH == "/data/litellm/dt_deduct_dead_letter.jsonl"
    target = tmp_path / "vol" / "dead.jsonl"
    assert module.ensure_dead_letter_writable(str(target)) is True
    assert (tmp_path / "vol").is_dir()
    # 不可写路径（父级是文件）明确返回 False 告警，不抛异常
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    assert module.ensure_dead_letter_writable(str(blocker / "dead.jsonl")) is False


# ---------- L-3 已退款回调止重试 / 缺金额·流水号拒绝 ----------

def _order(session, no, status="pending", provider="epay"):
    session.add(PaymentOrder(
        order_no=no, user_id="u-l3", sku_id="pro_monthly", title="t",
        amount_fen=1990, provider=provider, status=status,
        pricing_version="v1", grant_tokens=1_200_000,
        snapshot_tier="pro", snapshot_tier_days=30,
        late_payment_status="none", callback_count=0))
    session.commit()


def test_refunded_callback_acknowledges(db_env):
    session = db_env.session
    _order(session, "L3-1", status="refunded")
    ok, outcome = main.handle_payment_callback(
        session, "epay", "L3-1", trade_no="T-L3", amount_value="19.90")
    assert ok is True and outcome == "already_refunded"  # success 止重试
    log = session.query(AuditLog).filter_by(
        action="pay.callback_after_refund", target="L3-1").first()
    assert log is not None


def test_callback_missing_amount_or_trade_no_rejected(db_env):
    session = db_env.session
    _order(session, "L3-2")
    for kwargs, reason in [
        ({"trade_no": "T1", "amount_value": None}, "missing_amount"),
        ({"trade_no": "T1", "amount_value": ""}, "missing_amount"),
        ({"trade_no": "", "amount_value": "19.90"}, "missing_trade_no"),
    ]:
        ok, outcome = main.handle_payment_callback(session, "epay", "L3-2", **kwargs)
        assert ok is False and outcome == reason
    logs = session.query(AuditLog).filter_by(
        action="pay.callback_rejected", target="L3-2").all()
    assert len(logs) == 3
    order = session.query(PaymentOrder).filter_by(order_no="L3-2").first()
    assert order.status == "pending"  # 未履约
