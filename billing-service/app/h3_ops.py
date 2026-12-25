"""批H3 运维能力：metrics 计数、结构化日志、死信重放/终释放、存量 uid 核对。

新逻辑独立模块（ROADMAP：新逻辑不堆进 main.py）。死信文件为 JSONL，
每行 {ts,user_id,payload,error}；重放/终释放以 sidecar 状态文件
``<path>.state.json`` 记录 request_id -> replayed|abandoned，幂等：
已标记的记录不再重复处理。重放扣费走与 /internal/deduct 相同的
账本幂等键 (user_id, request_id) 唯一索引，重复重放不双扣。
"""

import json
import logging
import os
import threading
from collections import Counter
from datetime import datetime, timezone

logger = logging.getLogger("billing.h3")

# ---- M-10 metrics：进程内计数（多副本各自计数，聚合靠抓取端求和，登记口径）----
_metrics = Counter()
_metrics_lock = threading.Lock()


def inc_metric(name: str, amount: int = 1) -> None:
    with _metrics_lock:
        _metrics[name] += amount


def metrics_snapshot() -> dict:
    with _metrics_lock:
        return dict(_metrics)


def render_metrics(extra_gauges: dict = None) -> str:
    """Prometheus 文本格式。extra_gauges 为抓取时现查的 gauge（如迟到队列深度）。"""
    lines = []
    for name, value in sorted(metrics_snapshot().items()):
        lines.append(f"# TYPE dt_{name} counter")
        lines.append(f"dt_{name} {value}")
    for name, value in sorted((extra_gauges or {}).items()):
        lines.append(f"# TYPE dt_{name} gauge")
        lines.append(f"dt_{name} {value}")
    return "\n".join(lines) + "\n"


def structured_log(event: str, **fields) -> None:
    """M-10 结构化日志：单行 JSON，字段经调用方脱敏（不传密钥/签名原文）。"""
    record = {"ts": datetime.now(timezone.utc).isoformat(), "event": event}
    record.update(fields)
    logger.info(json.dumps(record, ensure_ascii=False, default=str))


# ---- M-4 死信重放 / 终释放 ----
def _state_path(dead_letter_path: str) -> str:
    return dead_letter_path + ".state.json"


def load_dead_letter_state(dead_letter_path: str) -> dict:
    try:
        with open(_state_path(dead_letter_path), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_dead_letter_state(dead_letter_path: str, state: dict) -> None:
    directory = os.path.dirname(os.path.abspath(dead_letter_path))
    os.makedirs(directory, exist_ok=True)
    tmp = _state_path(dead_letter_path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, _state_path(dead_letter_path))


def read_dead_letters(dead_letter_path: str) -> list:
    records = []
    try:
        with open(dead_letter_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    records.append({"_malformed": line[:200]})
                    continue
                if isinstance(rec, dict):
                    records.append(rec)
    except OSError:
        return []
    return records


def dead_letter_key(record: dict) -> str:
    payload = record.get("payload") or {}
    return str(payload.get("request_id") or record.get("request_id") or "")


def pending_dead_letters(dead_letter_path: str) -> list:
    state = load_dead_letter_state(dead_letter_path)
    pending = []
    for rec in read_dead_letters(dead_letter_path):
        key = dead_letter_key(rec)
        if key and key in state:
            continue
        pending.append(rec)
    return pending


# ---- canonical claim 存量核对 ----
def audit_stored_uids(db) -> dict:
    """核对存量 user_id 形态：空/超长/含空白/疑似邮箱等，输出计数与样本。

    只读核对，不改数据；迁移提醒见 README（切换 claim 前先跑本核对，
    样本与原生签发实际 claim 对照，必要时做 user_id 映射迁移）。
    """
    from .database import UserQuota

    rows = db.query(UserQuota.user_id).all()
    report = {"total": len(rows), "empty": 0, "too_long": 0,
              "whitespace": 0, "email_like": 0, "samples": []}
    for (uid,) in rows:
        uid = uid or ""
        flags = []
        if not uid.strip():
            report["empty"] += 1
            flags.append("empty")
        if len(uid) > 128:
            report["too_long"] += 1
            flags.append("too_long")
        if uid != uid.strip() or any(c.isspace() for c in uid):
            report["whitespace"] += 1
            flags.append("whitespace")
        if "@" in uid:
            report["email_like"] += 1
            flags.append("email_like")
        if flags and len(report["samples"]) < 20:
            report["samples"].append({"user_id": uid[:64], "flags": flags})
    return report
