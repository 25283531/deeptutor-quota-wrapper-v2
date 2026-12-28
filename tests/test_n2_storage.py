"""批N2 存储分档：配额/冻结不删/宽限/磁盘总闸/embedding 计入/服务端强制。"""

import os
from datetime import datetime, timedelta, timezone

import pytest

from app import config as cfg
from app import main as main_mod
from app import storage as st
from app.database import StorageUsage, UserQuota
from tests.helpers import load_sitecustomize, make_request

MB = 1024 * 1024


@pytest.fixture()
def scan_root(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "STORAGE_SCAN_ROOT", str(tmp_path))
    monkeypatch.setattr(cfg, "STORAGE_QUOTA_MB",
                        {"free": 1, "pro": 1024, "max": 5120})
    monkeypatch.setattr(cfg, "STORAGE_MAX_FILES",
                        {"free": 2, "pro": 2000, "max": 10000})
    return tmp_path


def _user(db, uid="alice", tier="free", balance=1_000_000):
    user = UserQuota(user_id=uid, tier=tier, token_balance=balance)
    db.add(user)
    db.commit()
    return user


def _write(root, uid, name, size):
    path = root / uid / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def test_tier_defaults_grace_and_gate():
    assert cfg.STORAGE_QUOTA_MB == {"free": 100, "pro": 1024, "max": 5120}
    assert cfg.storage_quota_bytes("free") == 100 * MB
    assert cfg.storage_quota_bytes("pro") == 1024 * MB
    assert cfg.storage_quota_bytes("max") == 5120 * MB
    assert cfg.STORAGE_GRACE_DAYS == 30
    assert cfg.STORAGE_DISK_GATE_PERCENT == 80


def test_scan_counts_index_and_skips_symlink_and_traversal(scan_root):
    _write(scan_root, "alice", "doc.pdf", 100)
    _write(scan_root, "alice", "index/vectors.bin", 50)  # embedding 索引计入
    os.symlink(scan_root / "alice" / "doc.pdf", scan_root / "alice" / "link.pdf")
    assert st.scan_user_usage(str(scan_root), "alice") == (150, 2)
    assert st.scan_user_usage(str(scan_root), "../alice") is None
    assert st.scan_user_usage(str(scan_root), "nobody") == (0, 0)
    assert st.scan_user_usage("/nonexistent-root", "alice") is None


def test_evaluate_allowed_and_incoming_exceeds(db_env, scan_root):
    user = _user(db_env.session)
    _write(scan_root, "alice", "a.bin", MB // 2)
    ok = st.evaluate(db_env.session, user, incoming_bytes=MB // 4)
    assert ok["allowed"] and ok["used_bytes"] == MB // 2
    over = st.evaluate(db_env.session, user, incoming_bytes=MB)
    assert not over["allowed"] and over["code"] == "STORAGE_QUOTA_EXCEEDED"


def test_over_quota_frozen_never_deleted_with_grace(db_env, scan_root):
    user = _user(db_env.session)
    path = _write(scan_root, "alice", "big.bin", 2 * MB)
    now = datetime.now(timezone.utc)
    result = st.evaluate(db_env.session, user, incoming_bytes=1, now=now)
    assert not result["allowed"] and result["code"] == "STORAGE_FROZEN"
    assert result["frozen"] and result["over_quota"]
    assert result["grace_until"] == (now + timedelta(days=30)).isoformat()
    assert path.exists()  # 超限不删存量
    # 宽限后仍冻结、不自动删
    later = st.evaluate(db_env.session, user, incoming_bytes=1,
                        now=now + timedelta(days=31))
    assert not later["allowed"] and path.exists()
    # 删除存量后恢复（over_since 清除）
    path.unlink()
    freed = st.evaluate(db_env.session, user, incoming_bytes=1)
    assert freed["allowed"] and not freed["frozen"]


def test_file_count_limit(db_env, scan_root):
    user = _user(db_env.session)
    _write(scan_root, "alice", "a.bin", 1)
    _write(scan_root, "alice", "b.bin", 1)
    result = st.evaluate(db_env.session, user, incoming_bytes=1, incoming_files=1)
    assert not result["allowed"] and result["code"] == "STORAGE_FILE_LIMIT"


def test_disk_gate_blocks_additions_and_registration(db_env, scan_root, monkeypatch):
    user = _user(db_env.session)
    monkeypatch.setattr(st, "disk_gate_state", lambda path=None: {
        "path": str(scan_root), "used_percent": 85, "gate_percent": 80,
        "triggered": True})
    result = st.evaluate(db_env.session, user, incoming_bytes=1)
    assert not result["allowed"] and result["code"] == "DISK_GATE"
    monkeypatch.setattr(cfg, "REGISTRATION_ENABLED", True)
    monkeypatch.setattr(main_mod.reg, "kill_switch_active", lambda db: False)
    assert main_mod._registration_unavailable(db_env.session) is not None


def test_embedding_estimate_requires_balance(db_env, scan_root):
    user = _user(db_env.session, balance=10)
    result = st.evaluate(db_env.session, user, incoming_bytes=MB // 2)
    assert not result["allowed"] and result["code"] == "EMBEDDING_BALANCE"
    assert result["embedding_estimate_tokens"] == (MB // 2) // 4


def test_embedding_feature_charged_other_models_still_fail_closed():
    weighted, feat, mult, _ = cfg.calc_charge("text-embedding-x", 1000, "embedding")
    assert (weighted, feat, mult) == (1000, "embedding", 1.0)
    with pytest.raises(ValueError):
        cfg.calc_charge("unknown-model", 1000, "chat")
    with pytest.raises(ValueError):
        cfg.calc_charge("tutor-fast", 1000, "unknown-feature")


def test_overlay_storage_write_guard_paths_and_methods():
    sc = load_sitecustomize()
    assert sc.is_storage_write("/api/knowledge/upload", "POST")
    assert sc.is_storage_write("/api/kb/docs", "PUT")
    assert not sc.is_storage_write("/api/knowledge/docs", "GET")  # 存量可读
    assert not sc.is_storage_write("/api/knowledge/docs/1", "DELETE")  # 可删
    assert not sc.is_storage_write("/api/chat", "POST")


def test_admin_report_sets_over_since_and_audits(db_env, scan_root, monkeypatch):
    monkeypatch.setattr(cfg, "STORAGE_SCAN_ROOT", "/nonexistent-root")
    _user(db_env.session)
    req = main_mod.StorageReportRequest(user_id="alice", used_bytes=2 * MB,
                                        file_count=3)
    out = main_mod.admin_storage_report(req, make_request(), db_env.session)
    assert out["over_quota"]
    row = db_env.session.query(StorageUsage).filter_by(user_id="alice").one()
    assert row.source == "report" and row.over_since is not None
    overview = main_mod.admin_storage(make_request(), db_env.session)
    assert overview["over_quota_users"][0]["user_id"] == "alice"
    assert overview["over_quota_users"][0]["grace_until"] is not None


def test_config_guard_rejects_non_monotonic_quota(monkeypatch):
    monkeypatch.setattr(cfg, "STORAGE_QUOTA_MB",
                        {"free": 2048, "pro": 1024, "max": 5120})
    with pytest.raises(RuntimeError, match="存储配额"):
        cfg.validate_runtime_config()
