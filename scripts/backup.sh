#!/usr/bin/env sh
# 备份 DATA_ROOT（billing SQLite / redis AOF+RDB / deeptutor data / caddy 数据）。
# 用法：DATA_ROOT=./data BACKUP_DIR=./backups sh scripts/backup.sh
# 说明：SQLite 使用在线备份 API 生成一致性快照；其他目录直接 tar 归档。
# 安全口径（审计 C-1 热修）：
#   - billing/billing.db 缺失时默认失败退出（防 DATA_ROOT 指错产出无账本的“成功备份”）；
#     PostgreSQL 部署确无 SQLite 文件时，显式 BACKUP_ALLOW_MISSING_BILLING_DB=1 跳过，
#     账本须另行 pg_dump，脚本会打印警告。
#   - 快照单独 append 进归档，不与 --exclude 同一次 tar，避免快照被 exclude 误杀。
#   - 结尾自检：归档内含 billing/billing.db 且解出大小 > 0，否则删半成品并 exit 1。
#   - umask 077，BACKUP_DIR 700，归档 600。
set -eu
umask 077

DATA_ROOT="${DATA_ROOT:-./data}"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
RETAIN_DAYS="${RETAIN_DAYS:-14}"
ALLOW_MISSING_DB="${BACKUP_ALLOW_MISSING_BILLING_DB:-0}"
STAMP="$(date +%Y%m%d-%H%M%S)"
ARCHIVE="$BACKUP_DIR/deeptutor-quota-backup-$STAMP.tar.gz"

if [ ! -d "$DATA_ROOT" ]; then
  echo "DATA_ROOT not found: $DATA_ROOT" >&2
  exit 1
fi

DB_PATH="$DATA_ROOT/billing/billing.db"
if [ ! -f "$DB_PATH" ]; then
  if [ "$ALLOW_MISSING_DB" = "1" ]; then
    echo "WARNING: $DB_PATH not found; BACKUP_ALLOW_MISSING_BILLING_DB=1, archive will NOT contain billing.db (use pg_dump for the ledger)" >&2
  else
    echo "billing.db not found: $DB_PATH (refusing to write a backup without the billing ledger; set BACKUP_ALLOW_MISSING_BILLING_DB=1 only for PostgreSQL deployments)" >&2
    exit 1
  fi
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
STAGE="$(mktemp -d)"
TMP_TAR="$STAGE/backup.tar"
trap 'rm -rf "$STAGE"' EXIT

# 1) 先归档 DATA_ROOT，排除在线 SQLite 原文件（含 WAL/SHM），快照稍后单独 append。
#    exclude 同时写 ./ 前缀与无前缀两种形态，兼容不同 tar 的匹配规则。
if [ -f "$DB_PATH" ]; then
  if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 not found: cannot create a consistent SQLite snapshot of $DB_PATH" >&2
    exit 1
  fi
  mkdir -p "$STAGE/billing"
  python3 - "$DB_PATH" "$STAGE/billing/billing.db" <<'PY'
import sqlite3
import sys

src = sqlite3.connect(sys.argv[1], timeout=30)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close()
src.close()
PY
  tar -cf "$TMP_TAR" \
    --exclude='./billing/billing.db' --exclude='billing/billing.db' \
    --exclude='./billing/billing.db-wal' --exclude='billing/billing.db-wal' \
    --exclude='./billing/billing.db-shm' --exclude='billing/billing.db-shm' \
    -C "$DATA_ROOT" .
  # 2) 快照单独 append：不带任何 --exclude，不会被误杀。
  tar -rf "$TMP_TAR" -C "$STAGE" ./billing/billing.db
else
  tar -cf "$TMP_TAR" -C "$DATA_ROOT" .
fi

gzip -c "$TMP_TAR" > "$ARCHIVE"
chmod 600 "$ARCHIVE"

# 3) 结尾自检：归档必须含 billing/billing.db 且解出大小 > 0，否则删半成品失败退出。
if [ -f "$DB_PATH" ]; then
  MEMBER="$(tar -tzf "$ARCHIVE" | grep -E '(^|/)billing/billing\.db$' | head -n 1 || true)"
  if [ -z "$MEMBER" ]; then
    echo "backup self-check failed: billing/billing.db missing from $ARCHIVE" >&2
    rm -f "$ARCHIVE"
    exit 1
  fi
  SIZE="$(tar -xzOf "$ARCHIVE" "$MEMBER" | wc -c | tr -d ' ')"
  if [ "$SIZE" -le 0 ]; then
    echo "backup self-check failed: $MEMBER in $ARCHIVE is empty" >&2
    rm -f "$ARCHIVE"
    exit 1
  fi
  echo "backup self-check ok: $MEMBER ($SIZE bytes)"
fi

# 仅保留最近 RETAIN_DAYS 天的备份
find "$BACKUP_DIR" -name 'deeptutor-quota-backup-*.tar.gz' -mtime +"$RETAIN_DAYS" -delete 2>/dev/null || true

echo "backup written: $ARCHIVE"
