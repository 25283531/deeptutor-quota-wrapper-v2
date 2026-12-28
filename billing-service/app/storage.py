"""批N2 存储分档：用量核算、超限冻结（不删）、宽限、磁盘总闸。

口径（D4/D5 拍板）：
- 配额 free 100MB / pro 1GB / max 5GB（config.STORAGE_QUOTA_MB，MiB），
  文件数上限并设；核算按知识库目录实际占用（含向量索引，embedding
  占用计入），向量化 token 另计入额度扣减（feature=embedding）。
- 超限：冻结新增/扩容，存量可读可删，**永不自动删数据**；首次检出
  超限记 over_since，宽限 STORAGE_GRACE_DAYS（默认 30）天为保留期，
  宽限后仍不自动删，管理员删除须审计（本批不提供自动删除路径）。
- 磁盘总闸：扫描根所在盘使用率 >= STORAGE_DISK_GATE_PERCENT（默认
  80）时暂停一切新增上传与新注册，防盘满拖垮 SQLite。
- 服务端强制：overlay 守卫知识库写路径，写前调 billing
  /internal/storage/check 预检（incoming_bytes 预检 + 当前用量 +
  磁盘总闸 + embedding 预估余额）；billing 不可达时写路径
  fail-closed，读/删路径不经守卫、不受影响。
"""

import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple

from . import config as cfg
from .database import StorageUsage
from .membership import ensure_utc


def _safe_user_dir(root: str, user_id: str) -> Optional[Path]:
    """<root>/<user_id> 目录；user_id 含路径分隔/.. 一律拒绝（防穿越）。"""
    uid = (user_id or "").strip()
    if not uid or uid in (".", "..") or "/" in uid or "\\" in uid or "\x00" in uid:
        return None
    base = Path(root)
    target = base / uid
    try:
        if target.resolve().parent != base.resolve():
            return None
    except OSError:
        return None
    return target


def scan_user_usage(root: str, user_id: str) -> Optional[Tuple[int, int]]:
    """扫描用户目录实际占用（字节, 文件数），含索引文件。

    root 不存在/为空返回 None（未核算，不伪造 0）；用户目录不存在
    同样返回 None（小江 N2 必改：核算零值不覆盖——目录缺失多为
    挂载未就绪/uid 口径不符，伪造 0 会抹掉已记录用量解冻超限
    用户）；目录存在但为空才是确认的 (0, 0)。符号链接不跟随
    （防链出扫描根重复计数/穿越）。
    """
    if not root or not os.path.isdir(root):
        return None
    target = _safe_user_dir(root, user_id)
    if target is None:
        return None
    if not target.is_dir():
        return None
    total = 0
    count = 0
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        dirnames[:] = [d for d in dirnames
                       if not os.path.islink(os.path.join(dirpath, d))]
        for name in filenames:
            fpath = os.path.join(dirpath, name)
            if os.path.islink(fpath):
                continue
            try:
                total += os.path.getsize(fpath)
                count += 1
            except OSError:
                continue
    return (total, count)


def disk_gate_state(path: Optional[str] = None) -> dict:
    """磁盘总闸状态：使用率 >= 阈值即 triggered。路径不存在退 /data、/。"""
    candidates = [path or cfg.STORAGE_SCAN_ROOT, "/data", "/"]
    for cand in candidates:
        if cand and os.path.exists(cand):
            try:
                usage = shutil.disk_usage(cand)
            except OSError:
                continue
            percent = (usage.used * 100 // usage.total) if usage.total else 0
            return {"path": cand, "used_percent": int(percent),
                    "gate_percent": cfg.STORAGE_DISK_GATE_PERCENT,
                    "triggered": percent >= cfg.STORAGE_DISK_GATE_PERCENT}
    return {"path": None, "used_percent": None,
            "gate_percent": cfg.STORAGE_DISK_GATE_PERCENT, "triggered": True}


def refresh_usage(db, user_id: str, tier: str,
                  now: Optional[datetime] = None) -> StorageUsage:
    """刷新并持久化用户用量：扫描值与已记录值取大（上报/扫描任一
    来源检出的占用都不被另一来源的低值抹掉）；维护 over_since。"""
    now = ensure_utc(now) or datetime.now(timezone.utc)
    row = db.query(StorageUsage).filter(StorageUsage.user_id == user_id).first()
    if row is None:
        row = StorageUsage(user_id=user_id, used_bytes=0, file_count=0)
        db.add(row)
        db.flush()
    scanned = scan_user_usage(cfg.STORAGE_SCAN_ROOT, user_id)
    if scanned is not None:
        if scanned == (0, 0) and (int(row.used_bytes or 0) > 0
                                  or int(row.file_count or 0) > 0) \
                and row.source == "report":
            # 核算零值不覆盖（小江 N2 必改）：管理员上报的正用量
            # 不被一次扫到空目录抹掉（挂载口径/目录迁移期间防误
            # 解冻）；确已清空由管理员显式上报 0 清除（审计留痕）。
            # 上次来源为 scan 的零值是文件系统确认的清空，照常覆盖。
            pass
        else:
            # 扫描为文件系统真相（含删除后释放）
            row.used_bytes, row.file_count = scanned
            row.source = "scan"
            row.scanned_at = now
    quota = cfg.storage_quota_bytes(tier)
    if int(row.used_bytes or 0) > quota:
        if row.over_since is None:
            row.over_since = now
    else:
        row.over_since = None
    row.updated_at = now
    db.commit()
    db.refresh(row)
    return row


def evaluate(db, user, incoming_bytes: int = 0, incoming_files: int = 1,
             now: Optional[datetime] = None) -> dict:
    """新增写入预检（服务端强制判定，纯判定不删任何数据）。"""
    now = ensure_utc(now) or datetime.now(timezone.utc)
    row = refresh_usage(db, user.user_id, user.tier, now)
    quota = cfg.storage_quota_bytes(user.tier)
    max_files = cfg.storage_max_files(user.tier)
    used = int(row.used_bytes or 0)
    files = int(row.file_count or 0)
    incoming_bytes = max(0, int(incoming_bytes or 0))
    incoming_files = max(0, int(incoming_files or 0))
    disk = disk_gate_state()
    embedding_estimate = incoming_bytes // max(1, cfg.STORAGE_EMBEDDING_BYTES_PER_TOKEN)
    over_since = ensure_utc(row.over_since)
    grace_until = (over_since + timedelta(days=cfg.STORAGE_GRACE_DAYS)
                   if over_since else None)
    result = {
        "allowed": True, "reason": "OK", "code": "OK",
        "tier": user.tier, "used_bytes": used, "quota_bytes": quota,
        "file_count": files, "max_files": max_files,
        "incoming_bytes": incoming_bytes,
        "embedding_estimate_tokens": embedding_estimate,
        "over_quota": used > quota, "frozen": used > quota,
        "over_since": over_since.isoformat() if over_since else None,
        "grace_until": grace_until.isoformat() if grace_until else None,
        "grace_days": cfg.STORAGE_GRACE_DAYS,
        "disk": disk,
        # 本次写入预留上限（小江 N2 必改）：overlay 流式计数中止
        # 的硬顶，取配额余量与 embedding 余额可覆盖字节数之小；
        # chunked 无 Content-Length / 声明长度造假时超顶即中止，
        # 不再按 incoming=0 放行整包。拒绝时为 0。
        "reservation_bytes": max(0, min(
            quota - used,
            int(user.token_balance or 0)
            * max(1, cfg.STORAGE_EMBEDDING_BYTES_PER_TOKEN))),
    }
    if disk["triggered"]:
        result.update(allowed=False, reservation_bytes=0, code="DISK_GATE",
                      reason="全站存储已达磁盘总闸阈值，暂停新增上传（存量可读可删）")
        return result
    if used > quota:
        result.update(allowed=False, reservation_bytes=0, code="STORAGE_FROZEN",
                      reason=(f"存储已超 {user.tier} 档配额，新增已冻结"
                              f"（存量保留不删，宽限 {cfg.STORAGE_GRACE_DAYS} 天；"
                              "删除存量或升级后恢复）"))
        return result
    if used + incoming_bytes > quota:
        result.update(allowed=False, reservation_bytes=0, code="STORAGE_QUOTA_EXCEEDED",
                      reason="本次上传将超过存储配额，已拒绝（存量不受影响）")
        return result
    if files + incoming_files > max_files:
        result.update(allowed=False, reservation_bytes=0, code="STORAGE_FILE_LIMIT",
                      reason="文件数将超过档位上限，已拒绝")
        return result
    if embedding_estimate > int(user.token_balance or 0):
        result.update(allowed=False, reservation_bytes=0, code="EMBEDDING_BALANCE",
                      reason="余额不足以覆盖本次向量化（embedding）预估消耗")
        return result
    return result
