#!/usr/bin/env sh
# 备份 DATA_ROOT（billing SQLite / redis AOF+RDB / deeptutor data / caddy 数据）。
# 用法：DATA_ROOT=./data BACKUP_DIR=./backups sh scripts/backup.sh
# 说明：SQLite 优先使用 sqlite3 在线备份 API 生成一致性快照；其他目录直接 tar 归档。
set -eu

DATA_ROOT="${DATA_ROOT:-./data}"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
RETAIN_DAYS="${RETAIN_DAYS:-14}"
STAMP="$(date +%Y%m%d-%H%M%S)"
ARCHIVE="$BACKUP_DIR/deeptutor-quota-backup-$STAMP.tar.gz"

if [ ! -d "$DATA_ROOT" ]; then
  echo "DATA_ROOT not found: $DATA_ROOT" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

EXCLUDES=""
if [ -f "$DATA_ROOT/billing/billing.db" ] && command -v python3 >/dev/null 2>&1; then
  mkdir -p "$STAGE/billing"
  python3 - "$DATA_ROOT/billing/billing.db" "$STAGE/billing/billing.db" <<'PY'
import sqlite3
import sys

src = sqlite3.connect(sys.argv[1], timeout=30)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close()
src.close()
PY
  EXCLUDES="--exclude=billing/billing.db --exclude=billing/billing.db-wal --exclude=billing/billing.db-shm"
fi

if [ -f "$STAGE/billing/billing.db" ]; then
  # shellcheck disable=SC2086
  tar -czf "$ARCHIVE" $EXCLUDES -C "$DATA_ROOT" . -C "$STAGE" billing/billing.db
else
  tar -czf "$ARCHIVE" -C "$DATA_ROOT" .
fi

# 仅保留最近 RETAIN_DAYS 天的备份
find "$BACKUP_DIR" -name 'deeptutor-quota-backup-*.tar.gz' -mtime +"$RETAIN_DAYS" -delete 2>/dev/null || true

echo "backup written: $ARCHIVE"
