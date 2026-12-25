"""批H3 运维能力：metrics 计数、结构化日志、死信重放/终释放、存量 uid 核对。

新逻辑独立模块（ROADMAP：新逻辑不堆进 main.py）。死信文件为 JSONL，
每行 {ts,user_id,payload,error}；重放/终释放以 sidecar 状态文件
``<path>.state.json`` 记录 request_id -> replayed|abandoned，幂等：
已标记的记录不再重复处理。重放扣费走与 /internal/deduct 相同的
账本幂等键 (user_id, request_id) 唯一索引，重复重放不双扣。
"""

import hashlib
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
    """读 JSONL 死信。畸形行（坏 JSON / 非 dict）不丢弃、不抛错，标记
    ``_malformed`` 并带物理行号 ``_line_no``，供毒丸隔离与 abandon 定位；
    正常 dict 记录同样标注行号（文件只追加，行号稳定）。"""
    records = []
    try:
        with open(dead_letter_path, encoding="utf-8") as fh:
            for line_no, line in enumerate(fh, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    records.append({"_malformed": line[:200],
                                    "_line_no": line_no})
                    continue
                if isinstance(rec, dict):
                    rec = dict(rec)
                    rec["_line_no"] = line_no
                    records.append(rec)
                else:
                    records.append({"_malformed": line[:200],
                                    "_line_no": line_no})
    except OSError:
        return []
    return records


def _scalar_str(value) -> str:
    if value is None or isinstance(value, (dict, list)):
        return ""
    return str(value).strip()


def dead_letter_key(record) -> str:
    """真实 request_id（账本幂等键）。payload 畸形（非 dict）不抛错，返回空。"""
    if not isinstance(record, dict):
        return ""
    payload = record.get("payload")
    if isinstance(payload, dict):
        key = _scalar_str(payload.get("request_id"))
        if key:
            return key
    return _scalar_str(record.get("request_id"))


def dead_letter_user_id(record) -> str:
    if not isinstance(record, dict):
        return ""
    payload = record.get("payload")
    if isinstance(payload, dict):
        user_id = _scalar_str(payload.get("user_id"))
        if user_id:
            return user_id
    return _scalar_str(record.get("user_id"))


def dead_letter_state_key(record) -> str:
    """sidecar 状态键：有 request_id 用之（兼容既有状态文件）；畸形/缺 id
    记录用 ``malformed:<行号>:<内容哈希>`` 合成键，使毒丸也可 abandon
    终释放，且内容相同的重复畸形行靠行号逐条处置、互不连带。"""
    key = dead_letter_key(record)
    if key:
        return key
    content = {k: v for k, v in record.items() if k != "_line_no"} \
        if isinstance(record, dict) else {"_malformed": str(record)}
    digest = hashlib.sha256(
        json.dumps(content, ensure_ascii=False, sort_keys=True,
                   default=str).encode("utf-8")).hexdigest()[:16]
    line_no = record.get("_line_no") if isinstance(record, dict) else None
    return f"malformed:{line_no}:{digest}" if line_no else f"malformed:{digest}"


def dead_letter_token_value(payload: dict, field: str) -> int:
    """token 字段严格解析：缺省 0；bool/非整数/负数/天文数字抛 ValueError，
    由调用方按畸形单条隔离，不中断整批。"""
    value = payload.get(field)
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError(field)
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(field)
        value = int(value)
    elif isinstance(value, str):
        value = int(value.strip(), 10)
    elif not isinstance(value, int):
        raise ValueError(field)
    if value < 0 or value > 10 ** 12:
        raise ValueError(field)
    return value


def is_malformed_dead_letter(record) -> bool:
    """不可重放的畸形记录（毒丸）：坏 JSON/非 dict、payload 非 dict、
    缺 request_id/user_id、token 字段不可解析。畸形只跳过重放，
    仍可 abandon 终释放。"""
    if not isinstance(record, dict) or "_malformed" in record:
        return True
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return True
    if not dead_letter_key(record) or not dead_letter_user_id(record):
        return True
    try:
        for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
            dead_letter_token_value(payload, field)
    except (ValueError, TypeError):
        return True
    return False


def pending_dead_letters(dead_letter_path: str, limit: int = None,
                         include_malformed: bool = True) -> list:
    """待处理死信：先过滤已处置（replayed/abandoned，含畸形合成键）与
    （可选）畸形记录，再按 limit 截取——毒丸在队首不占用 limit 名额，
    后续正常记录能凑满 limit。"""
    state = load_dead_letter_state(dead_letter_path)
    pending = []
    for rec in read_dead_letters(dead_letter_path):
        if dead_letter_state_key(rec) in state:
            continue
        if not include_malformed and is_malformed_dead_letter(rec):
            continue
        pending.append(rec)
        if limit is not None and len(pending) >= limit:
            break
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
