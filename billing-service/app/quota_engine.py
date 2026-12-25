"""基于 Redis ZSET 租约的原子并发控制引擎（余额以数据库为唯一真相源）。

并发槽位按 lease_id 归属：
- acquire：先清理已过期租约，再按 ZCARD 判断并发上限并写入 lease（score=到期毫秒时间戳），
  同时在 meta hash 记录创建时间与续期次数
- release：仅 ZREM 自己的 lease_id，绝不误删他人槽位
- refresh：仅续期自己仍存在的 lease；单租约最大总时长
  （LEASE_MAX_LIFETIME_SECONDS）或最大续期次数
  （LEASE_MAX_REFRESH_COUNT）任一超限拒绝续期并释放槽位，
  防僵尸长流式永久占槽（批H2 阻塞修复）
"""

import logging
import time
import uuid
from typing import Optional

import redis
from . import config as cfg
from .config import LEASE_TTL_SECONDS, REDIS_URL

logger = logging.getLogger("billing.quota_engine")

LUA_ACQUIRE_LEASE = """
local lease_key = KEYS[1]
local meta_key = KEYS[2]
local now_ms = tonumber(ARGV[1])
local max_conc = tonumber(ARGV[2])
local ttl_ms = tonumber(ARGV[3])
local lease_id = ARGV[4]
local meta_ttl_ms = tonumber(ARGV[5])

redis.call('ZREMRANGEBYSCORE', lease_key, '-inf', now_ms)
-- 批H3 登记：同 lease_id 重复 acquire 幂等（仍有效时直接成功，
-- 不重置 meta 创建时间/续期次数、不延长到期、不重复占槽）
local existing = redis.call('ZSCORE', lease_key, lease_id)
if existing and tonumber(existing) > now_ms then
    return {1, tonumber(redis.call('ZCARD', lease_key) or '0'), 'OK_IDEMPOTENT'}
end
local current = tonumber(redis.call('ZCARD', lease_key) or '0')
if current >= max_conc then
    return {0, current, 'CONCURRENCY_LIMIT'}
end

redis.call('ZADD', lease_key, now_ms + ttl_ms, lease_id)
redis.call('PEXPIRE', lease_key, ttl_ms * 2)
redis.call('HSET', meta_key, lease_id, now_ms .. ':0')
redis.call('PEXPIRE', meta_key, meta_ttl_ms)
return {1, current + 1, 'OK'}
"""

LUA_RELEASE_LEASE = """
local removed = redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('HDEL', KEYS[2], ARGV[1])
return removed
"""

# 返回 1=续期成功，0=租约不存在/已过期，-1=超最大时长/次数已释放
LUA_REFRESH_LEASE = """
local lease_key = KEYS[1]
local meta_key = KEYS[2]
local lease_id = ARGV[1]
local expire_at = tonumber(ARGV[2])
local ttl_ms = tonumber(ARGV[3])
local now_ms = tonumber(ARGV[4])
local max_lifetime_ms = tonumber(ARGV[5])
local max_refresh = tonumber(ARGV[6])
local meta_ttl_ms = tonumber(ARGV[7])

local score = redis.call('ZSCORE', lease_key, lease_id)
if not score then
    return 0
end
if tonumber(score) <= now_ms then
    redis.call('ZREM', lease_key, lease_id)
    redis.call('HDEL', meta_key, lease_id)
    return 0
end

local created_ms = nil
local refreshes = 0
local meta = redis.call('HGET', meta_key, lease_id)
if meta then
    local c, r = string.match(meta, '^(%d+):(%d+)$')
    if c then
        created_ms = tonumber(c)
        refreshes = tonumber(r)
    end
end
if not created_ms then
    -- 存量租约无 meta：以到期时刻减 TTL 近似创建时间
    created_ms = tonumber(score) - ttl_ms
    refreshes = 0
end

if now_ms - created_ms >= max_lifetime_ms or refreshes >= max_refresh then
    redis.call('ZREM', lease_key, lease_id)
    redis.call('HDEL', meta_key, lease_id)
    return -1
end

local capped_expire = math.min(expire_at, created_ms + max_lifetime_ms)
redis.call('ZADD', lease_key, capped_expire, lease_id)
redis.call('PEXPIRE', lease_key, ttl_ms * 2)
redis.call('HSET', meta_key, lease_id, created_ms .. ':' .. (refreshes + 1))
redis.call('PEXPIRE', meta_key, meta_ttl_ms)
return 1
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

    @staticmethod
    def _meta_key(user_id: str) -> str:
        return f"dt:lease_meta:{user_id}"

    def _meta_ttl_ms(self) -> int:
        return (max(0, int(cfg.LEASE_MAX_LIFETIME_SECONDS)) * 1000
                + self.lease_ttl_ms * 2)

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
            keys=[self._lease_key(user_id), self._meta_key(user_id)],
            args=[now_ms, int(max_conc), self.lease_ttl_ms, lease_id,
                  self._meta_ttl_ms()],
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
        removed = self._release(
            keys=[self._lease_key(user_id), self._meta_key(user_id)],
            args=[lease_id],
        )
        return bool(int(removed or 0))

    def refresh_lease(self, user_id: str, lease_id: str) -> bool:
        lease_id = (lease_id or "").strip()
        if not lease_id:
            return False
        now_ms = int(time.time() * 1000)
        result = int(self._refresh(
            keys=[self._lease_key(user_id), self._meta_key(user_id)],
            args=[lease_id, now_ms + self.lease_ttl_ms, self.lease_ttl_ms,
                  now_ms,
                  max(0, int(cfg.LEASE_MAX_LIFETIME_SECONDS)) * 1000,
                  max(0, int(cfg.LEASE_MAX_REFRESH_COUNT)),
                  self._meta_ttl_ms()],
        ) or 0)
        if result < 0:
            logger.error(
                "lease refresh cap exceeded, lease released user=%s lease=%s "
                "max_lifetime=%ss max_refresh=%s",
                user_id, lease_id,
                cfg.LEASE_MAX_LIFETIME_SECONDS, cfg.LEASE_MAX_REFRESH_COUNT,
            )
            return False
        return result == 1


quota_engine = QuotaEngine()
