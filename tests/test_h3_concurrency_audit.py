"""批H3：并发 CAS/行锁、审计同事务、queued 过期、debt 并发、迟到二次
trade_no、M-3/M-4/M-5/M-8/M-9/M-10、L 项、nonce 共享、uid 核对、租约幂等。"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import text

from app import config as cfg
from app import main
from app.database import (AuditLog, EntitlementEvent, InternalNonce,
                          LatePaymentCase, PaymentOrder, TokenLedger,
                          UserQuota, migrate_db)
from app.entitlements import recompute_entitlements
from tests.helpers import jwt_headers, make_request

ROOT = Path(__file__).resolve().parents[1]


def _order(session, no, uid="u-h3", status="pending", expire_at=None, **kw):
    o = PaymentOrder(order_no=no, user_id=uid, sku_id="pro_monthly", title="t",
                     amount_fen=1990, provider="epay", status=status,
                     expire_at=expire_at, pricing_version="v1",
                     grant_tokens=1000, snapshot_tier="pro", snapshot_tier_days=30,
                     late_payment_status="none", callback_count=0, **kw)
    session.add(o); session.commit(); return o


def test_concurrent_fulfill_only_once(db_env):
    _order(db_env.session, "H3-F1")
    def run(_):
        s = db_env.Session()
        try:
            return main.fulfill_order_idempotent(s, "H3-F1", trade_no="T1",
                                                 paid_amount_fen=1990)
        finally:
            s.close()
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(run, range(8)))
    assert any(results)
    s = db_env.Session(); s.expire_all()
    user = s.query(UserQuota).filter_by(user_id="u-h3").first()
    # signup bonus + 单次 grant 1000（debt=0 全额入账），不双发
    assert user.token_balance == 50_000 + 1000
    events = s.query(EntitlementEvent).filter_by(order_no="H3-F1",
                                                 event_type="grant").all()
    assert len(events) == 1
    s.close()


def test_admin_set_tier_audit_same_transaction(db_env, monkeypatch):
    # 审计写入失败时管理员写整体回滚（同事务）
    orig = main.record_audit
    def boom(*a, **k):
        raise RuntimeError("audit down")
    monkeypatch.setattr(main, "record_audit", boom)
    try:
        main.admin_set_tier(main.SetTierRequest(user_id="u-tx", tier="pro", days=30,
                                                grant_tokens=500),
                            make_request(method="POST"), db=db_env.session)
        raised = False
    except RuntimeError:
        raised = True
        db_env.session.rollback()
    monkeypatch.setattr(main, "record_audit", orig)
    assert raised
    db_env.session.expire_all()
    user = db_env.session.query(UserQuota).filter_by(user_id="u-tx").first()
    assert user is None or user.tier == "free"


def test_read_path_recompute_concurrent_and_queued_expire(db_env):
    s = db_env.session
    now = datetime.now(timezone.utc)
    s.add(UserQuota(user_id="u-q", tier="max", token_balance=0, debt_tokens=0,
                    tier_expires_at=now - timedelta(days=1)))
    # queued 窗口整体已过期：直接 expired + expire 留痕，不激活
    s.add(EntitlementEvent(user_id="u-q", event_type="deferred", tier="pro",
                           tier_days=30, status="queued", source_key="order:Q1",
                           created_at=now - timedelta(days=90)))
    s.commit()
    def read(_):
        sess = db_env.Session()
        try:
            u = main.get_or_create_user(sess, "u-q")
            return u.tier
        finally:
            sess.close()
    with ThreadPoolExecutor(max_workers=6) as ex:
        tiers = list(ex.map(read, range(6)))
    assert set(tiers) == {"free"}
    s.expire_all()
    ev = s.query(EntitlementEvent).filter_by(source_key="order:Q1").first()
    assert ev.status == "expired"
    assert s.query(EntitlementEvent).filter_by(event_type="expire").count() == 1


def test_debt_offset_concurrent_cas(db_env):
    s = db_env.session
    s.add(UserQuota(user_id="u-debt", tier="free", token_balance=0, debt_tokens=1000))
    s.commit()
    def grant(_):
        sess = db_env.Session()
        try:
            u = sess.query(UserQuota).filter_by(user_id="u-debt").first()
            out = main.apply_grant_with_debt_offset(sess, u, 600, source="t")
            sess.commit()
            return out
        finally:
            sess.close()
    with ThreadPoolExecutor(max_workers=4) as ex:
        outs = list(ex.map(grant, range(4)))
    # 总发放 2400，debt 1000 只抵扣一次总量，净入账 1400
    assert sum(o[0] for o in outs) == 1000
    assert sum(o[1] for o in outs) == 1400
    s.expire_all()
    u = s.query(UserQuota).filter_by(user_id="u-debt").first()
    assert u.debt_tokens == 0 and u.token_balance == 1400


def test_late_second_trade_no_rejected(db_env):
    s = db_env.session
    past = datetime.now(timezone.utc) - timedelta(hours=3)
    _order(s, "H3-LATE", status="closed", expire_at=past)
    ok, out = main.handle_payment_callback(s, "epay", "H3-LATE", trade_no="T-A",
                                           amount_value="19.90")
    assert ok and out == "late_queued"
    ok2, out2 = main.handle_payment_callback(s, "epay", "H3-LATE", trade_no="T-B",
                                             amount_value="19.90")
    assert not ok2 and out2 == "late_second_trade_no"
    s.expire_all()
    case = s.query(LatePaymentCase).filter_by(order_no="H3-LATE").first()
    assert case.trade_no == "T-A" and case.status == "queued"
    assert s.query(AuditLog).filter_by(
        action="pay.late_second_trade_no_rejected").first()


def test_dead_letter_replay_and_abandon(db_env, tmp_path, monkeypatch):
    path = tmp_path / "dl.jsonl"
    model = next(iter(cfg.MODEL_MULTIPLIERS))
    rec = {"ts": 1, "user_id": "u-dl",
           "payload": {"user_id": "u-dl", "model": model, "prompt_tokens": 10,
                       "completion_tokens": 10, "total_tokens": 20,
                       "request_id": "req-dl-1"}, "error": "x"}
    rec2 = dict(rec, payload=dict(rec["payload"], request_id="req-dl-2"))
    path.write_text(json.dumps(rec) + "\n" + json.dumps(rec2) + "\n")
    monkeypatch.setattr(cfg, "DEDUCT_DEAD_LETTER_PATH", str(path))
    s = db_env.session
    out = main.admin_dead_letter_action(
        main.DeadLetterActionRequest(action="replay", limit=1),
        make_request(method="POST"), db=s)
    assert out["replayed"] == 1 and out["pending_remaining"] == 1
    # 幂等：再重放不双扣（已标记跳过）
    out2 = main.admin_dead_letter_action(
        main.DeadLetterActionRequest(action="abandon", reason="核对放弃"),
        make_request(method="POST"), db=s)
    assert out2["abandoned"] == 1 and out2["pending_remaining"] == 0
    assert s.query(TokenLedger).filter_by(request_id="req-dl-1").count() == 1
    assert s.query(AuditLog).filter_by(action="admin.dead_letter_replay").first()
    assert s.query(AuditLog).filter_by(action="admin.dead_letter_abandon").first()


def test_metrics_and_uid_audit_and_expired_visible(db_env):
    s = db_env.session
    s.add(UserQuota(user_id="bad uid@example.com", tier="free", token_balance=0))
    s.commit()
    report = main.admin_uid_audit(db=s)
    assert report["email_like"] >= 1 and report["whitespace"] >= 1
    assert report["configured_uid_claim"] == cfg.DEEPTUTOR_JWT_UID_CLAIM
    body = main.metrics_endpoint(db=s).body.decode()
    assert "dt_late_payments_queued" in body and "dt_orders_pending" in body
    # M-9：过期订单/权益用户可见
    past = datetime.now(timezone.utc) - timedelta(days=1)
    _order(s, "H3-EXP", uid="u-vis", status="closed", expire_at=past)
    me = main.get_my_quota(make_request(headers=jwt_headers("u-vis")), db=s)
    assert me["recent_orders"][0]["expired"] is True
    assert "迟到付款" in me["recent_orders"][0]["status_note"]
    assert "entitlements" in me


def test_nonce_shared_store(db_env, monkeypatch):
    # DB 共享存储：清内存后同 nonce 仍被 DB 唯一约束拒绝（多副本口径）
    monkeypatch.setattr(main, "SessionLocal", db_env.Session)
    nonce = f"h3-{time.time_ns()}"
    now = time.time()
    assert main._nonce_seen_db(nonce, now, ts=now) is False
    main._internal_nonces.clear()
    assert main._nonce_seen_db(nonce, now, ts=now) is True
    assert db_env.session.query(InternalNonce).filter_by(nonce=nonce).first()


def test_lease_reacquire_idempotent_preserves_meta(lease_engine):
    engine, fake = lease_engine.engine, lease_engine.redis
    assert engine.check("u1", 50000, 1, acquire_slot=True, lease_id="L1")[0]
    meta_before = fake.hashes["dt:lease_meta:u1"]["L1"]
    score_before = fake.zsets["dt:lease:u1"]["L1"]
    # 续期一次改变 meta，再重复 acquire 不得重置
    assert engine.refresh_lease("u1", "L1")
    meta_after_refresh = fake.hashes["dt:lease_meta:u1"]["L1"]
    assert meta_after_refresh != meta_before
    # 并发上限=1 时同 lease 重复 acquire 仍幂等成功
    ok = engine.check("u1", 50000, 1, acquire_slot=True, lease_id="L1")
    assert ok[0] is True and ok[3] == "L1"
    assert fake.hashes["dt:lease_meta:u1"]["L1"] == meta_after_refresh
    assert len(fake.zsets["dt:lease:u1"]) == 1


def test_migration_indexes_and_assets(db_env):
    migrate_db(db_env.engine); migrate_db(db_env.engine)
    with db_env.engine.connect() as conn:
        names = {r[0] for r in conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='index'")).fetchall()}
    for idx in ("ix_payment_orders_user_created", "ix_payment_orders_status_expire",
                "ix_token_ledger_user_created", "ix_entitlement_user_status",
                "ix_audit_actor_created", "ix_internal_nonce_expires"):
        assert idx in names
    caddy = (ROOT / "caddy/Caddyfile").read_text()
    assert "Strict-Transport-Security" in caddy and "max_size" in caddy
    assert "remote_ip private_ranges" not in caddy  # 必修 6：公网无条件拦 admin
    compose = (ROOT / "docker-compose.yml").read_text()
    assert compose.count("/data/litellm") >= 2
    main_src = (ROOT / "billing-service/app/main.py").read_text()
    assert "asyncio.to_thread" in main_src  # M-3
