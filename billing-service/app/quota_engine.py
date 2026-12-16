"""基于 Redis 的原子并发控制引擎（余额以数据库为唯一真相源）。"""

import redis
from .config import REDIS_URL

LUA_ACQUIRE_SLOT = """
local conc_key = KEYS[1]
local max_conc = tonumber(ARGV[1])

local cur_conc = tonumber(redis.call('GET', conc_key) or '0')
if cur_conc >= max_conc then
    return {0, cur_conc, 'CONCURRENCY_LIMIT'}
end

redis.call('INCR', conc_key)
redis.call('EXPIRE', conc_key, 120)
return {1, cur_conc + 1, 'OK'}
"""


class QuotaEngine:
    def __init__(self):
        self.client = redis.Redis.from_url(REDIS_URL, decode_responses=True)
        self._acquire = self.client.register_script(LUA_ACQUIRE_SLOT)

    @staticmethod
    def _conc_key(user_id: str):
        return f"dt:conc:{user_id}"

    def check_and_acquire(self, user_id: str, db_balance: int, max_conc: int, acquire_slot: bool = False):
        """余额只读数据库传入的 db_balance；Redis 仅负责并发计数。"""
        balance = int(db_balance)
        if balance <= 0:
            return False, balance, "INSUFFICIENT_BALANCE"
        if not acquire_slot:
            return True, balance, "OK"
        allowed, _cur, reason = self._acquire(keys=[self._conc_key(user_id)], args=[int(max_conc)])
        return bool(allowed), balance, str(reason)

    def release_slot_on_error(self, user_id: str):
        conc_key = self._conc_key(user_id)
        cur = self.client.get(conc_key)
        if cur and int(cur) > 0:
            self.client.decr(conc_key)


quota_engine = QuotaEngine()
