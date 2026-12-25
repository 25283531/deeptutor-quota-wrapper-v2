"""审计 C-1/L-14 热修：backup.sh 真跑断言 + 恢复演练。

构造临时 DATA_ROOT（含 billing.db 建表写行），真跑 scripts/backup.sh，
断言归档含 billing.db、权限 600、解归档恢复后 integrity_check 与行数据正确；
billing 目录存在却无 db 时安全侧失败。
"""

import os
import sqlite3
import stat
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKUP_SH = ROOT / "scripts" / "backup.sh"


def _make_data_root(tmp_path: Path, with_db: bool = True) -> Path:
    data = tmp_path / "data"
    (data / "billing").mkdir(parents=True)
    (data / "redis").mkdir(parents=True)
    (data / "redis" / "dump.rdb").write_bytes(b"dummy-rdb")
    if with_db:
        conn = sqlite3.connect(data / "billing" / "billing.db")
        conn.execute("create table probe (id integer primary key, x text)")
        conn.executemany("insert into probe (x) values (?)", [("a",), ("b",), ("c",)])
        conn.commit()
        conn.close()
        # 模拟 WAL/SHM 残留：不应进归档，快照才是账本
        (data / "billing" / "billing.db-wal").write_bytes(b"wal")
        (data / "billing" / "billing.db-shm").write_bytes(b"shm")
    return data


def _run_backup(data: Path, backups: Path, extra_env=None):
    env = dict(os.environ)
    env.update({"DATA_ROOT": str(data), "BACKUP_DIR": str(backups)})
    env.pop("BACKUP_ALLOW_MISSING_BILLING_DB", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["sh", str(BACKUP_SH)], capture_output=True, text=True, env=env, timeout=60
    )


def test_backup_archive_contains_billing_db_and_restores(tmp_path):
    data = _make_data_root(tmp_path)
    backups = tmp_path / "backups"
    result = _run_backup(data, backups)
    assert result.returncode == 0, result.stderr
    assert "backup self-check ok" in result.stdout

    archives = list(backups.glob("deeptutor-quota-backup-*.tar.gz"))
    assert len(archives) == 1
    archive = archives[0]
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    assert stat.S_IMODE(backups.stat().st_mode) == 0o700

    with tarfile.open(archive, "r:gz") as tar:
        names = tar.getnames()
    db_members = [n for n in names if n.endswith("billing/billing.db")]
    assert len(db_members) == 1, names
    assert not any(n.endswith((".db-wal", ".db-shm")) for n in names), names
    assert any(n.endswith("redis/dump.rdb") for n in names), names

    # 恢复演练：解归档到临时目录，sqlite 读回 + 完整性校验
    restore = tmp_path / "restore"
    restore.mkdir()
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(restore, filter="data")
    restored_db = restore / "billing" / "billing.db"
    assert restored_db.is_file() and restored_db.stat().st_size > 0
    conn = sqlite3.connect(restored_db)
    try:
        assert conn.execute("pragma integrity_check").fetchone()[0] == "ok"
        rows = conn.execute("select x from probe order by id").fetchall()
        assert rows == [("a",), ("b",), ("c",)]
    finally:
        conn.close()


def test_backup_fails_when_billing_dir_exists_without_db(tmp_path):
    data = _make_data_root(tmp_path, with_db=False)
    backups = tmp_path / "backups"
    result = _run_backup(data, backups)
    assert result.returncode == 1
    assert "billing.db not found" in result.stderr
    assert not list(backups.glob("*.tar.gz")) if backups.exists() else True


def test_backup_missing_db_explicit_override_warns(tmp_path):
    """PostgreSQL 部署显式放行：归档可产出但必须警告不含账本。"""
    data = _make_data_root(tmp_path, with_db=False)
    backups = tmp_path / "backups"
    result = _run_backup(data, backups, {"BACKUP_ALLOW_MISSING_BILLING_DB": "1"})
    assert result.returncode == 0, result.stderr
    assert "WARNING" in result.stderr
    archives = list(backups.glob("deeptutor-quota-backup-*.tar.gz"))
    assert len(archives) == 1
    with tarfile.open(archives[0], "r:gz") as tar:
        assert not any(n.endswith("billing/billing.db") for n in tar.getnames())
