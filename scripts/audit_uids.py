#!/usr/bin/env python3
"""canonical claim 存量核对工具（批H3）：只读统计存量 user_id 形态。

用法（billing-service 目录或仓库根，DATABASE_URL 指向目标库）：
    DATABASE_URL=sqlite:////data/billing.db python3 scripts/audit_uids.py

切换 DEEPTUTOR_JWT_UID_CLAIM / 填 iss/aud 前先跑本工具，把样本与
DeepTutor 原生签发实际 claim 对照；不一致先做 user_id 映射迁移，
不要直接切换（否则同一用户被拆成新计费主体）。不改任何数据。
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "billing-service"))

from app.database import SessionLocal  # noqa: E402
from app.h3_ops import audit_stored_uids  # noqa: E402


def main() -> int:
    db = SessionLocal()
    try:
        print(json.dumps(audit_stored_uids(db), ensure_ascii=False, indent=2))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
