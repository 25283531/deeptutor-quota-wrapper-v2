"""基于 Redis ZSET 租约的原子并发控制引擎（余额以数据库为唯一真相源）。

并发槽位按 lease_id 归属：
- acquire：先清理已过期租约，再按 ZCARD 判断并发上限并写入 lease（score=到期毫秒时间戳）
- release：仅 ZREM 自己的 lease_id，绝不误删他人槽位
- refresh：仅续期自己仍存在的 lease
"""

import time
import uuid
from typing import Optional

import redis
from .config import LEASE_TTL_SECONDS, REDIS_URL

LUA_ACQUIRE_LEASE = """
local lease_key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local max_conc = tonumber(ARGV[2])
local ttl_ms = tonumber(ARGV[3])
local lease_id = ARGV[4]

redis.call('ZREMRANGEBYSCORE', lease_key, '-inf', now_ms)
local current = tonumber(redis.call('ZCARD', lease_key) or '0')
if current >= max_conc then
    return {0, current, 'CONCURRENCY_LIMIT'}
end

redis.call('ZADD', lease_key, now_ms + ttl_ms, lease_id)
redis.call('PEXPIRE', lease_key, ttl_ms * 2)
return {1, current + 1, 'OK'}
"""

LUA_RELEASE_LEASE = """
local removed = redis.call('ZREM', KEYS[1], ARGV[1])
return removed
"""

LUA_REFRESH_LEASE = """
local lease_key = KEYS[1]
local lease_id = ARGV[1]
local expire_at = tonumber(ARGV[2])
local ttl_ms = tonumber(ARGV[3])

if redis.call('ZSCORE', lease_key, lease_id) then
    redis.call('ZADD', lease_key, expire_at, lease_id)
    redis.call('PEXPIRE', lease_key, ttl_ms * 2)
    return 1
end
return 0
"""


class QuotaEngine:
    def __init__(self):
        self.client = redis.Redis.from_url(REDIS_URL, decode_responses=True)
        self._acquire = self.client.register_script(LUA_ACQUIRE_LEASE)
        self._release = self.client.register_script(LUA_RELEASE_LEASE)
        self._refresh = self.client.register_script(LUA_REFRESH_LEASE)
        self.lease_ttl_ms = max(30, int(LEASE_TTL_SECONDS)) * 1000

    @staticmethod
    def _lease_key(user_id: str) -> str:
        return f"dt:lease:{user_id}"

    def check(
        self,
        user_id: str,
        db_balance: int,
        max_conc: int,
        acquire_slot: bool = False,
        lease_id: Optional[str] = None,
    ):
        """返回 (allowed, balance, code, lease_id)。余额只读数据库传入值。"""
        balance = int(db_balance)
        if balance <= 0:
            return False, balance, "INSUFFICIENT_BALANCE", None
        if not acquire_slot:
            return True, balance, "OK", None

        lease_id = (lease_id or "").strip() or uuid.uuid4().hex
        now_ms = int(time.time() * 1000)
        allowed, _current, reason = self._acquire(
            keys=[self._lease_key(user_id)],
            args=[now_ms, int(max_conc), self.lease_ttl_ms, lease_id],
        )
        if not allowed:
            return False, balance, str(reason), None
        return True, balance, "OK", lease_id

    def ping(self) -> bool:
        """健康检查：探测 Redis 连通性。"""
        return bool(self.client.ping())

    # 兼容旧调用名
    def check_and_acquire(self, user_id: str, db_balance: int, max_conc: int, acquire_slot: bool = False):
        allowed, balance, code, _lease = self.check(
            user_id=user_id,
            db_balance=db_balance,
            max_conc=max_conc,
            acquire_slot=acquire_slot,
        )
        return allowed, balance, code

    def release_lease(self, user_id: str, lease_id: str) -> bool:
        lease_id = (lease_id or "").strip()
        if not lease_id:
            return False
        removed = self._release(keys=[self._lease_key(user_id)], args=[lease_id])
        return bool(int(removed or 0))

    def refresh_lease(self, user_id: str, lease_id: str) -> bool:
        lease_id = (lease_id or "").strip()
        if not lease_id:
            return False
        now_ms = int(time.time() * 1000)
        refreshed = self._refresh(
            keys=[self._lease_key(user_id)],
            args=[lease_id, now_ms + self.lease_ttl_ms, self.lease_ttl_ms],
        )
        return bool(int(refreshed or 0))


quota_engine = QuotaEngine()
