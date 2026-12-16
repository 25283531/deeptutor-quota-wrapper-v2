"""基于 Redis Lua 脚本的原子并发控制与防超扣引擎。"""

import redis
from .config import REDIS_URL

LUA_ACQUIRE_SLOT = """
local balance_key = KEYS[1]
local conc_key = KEYS[2]
local max_conc = tonumber(ARGV[1])
local default_balance = tonumber(ARGV[2])

local bal = redis.call('GET', balance_key)
if not bal then
    redis.call('SET', balance_key, default_balance)
    bal = default_balance
else
    bal = tonumber(bal)
end

if bal <= 0 then
    return {0, bal, 'INSUFFICIENT_BALANCE'}
end

local cur_conc = tonumber(redis.call('GET', conc_key) or '0')
if cur_conc >= max_conc then
    return {0, bal, 'CONCURRENCY_LIMIT'}
end

redis.call('INCR', conc_key)
redis.call('EXPIRE', conc_key, 120)
return {1, bal, 'OK'}
"""

LUA_SETTLE_TOKENS = """
local balance_key = KEYS[1]
local conc_key = KEYS[2]
local deduct = tonumber(ARGV[1])
local db_balance = tonumber(ARGV[2])

local bal = redis.call('GET', balance_key)
if not bal then
    bal = db_balance
else
    bal = tonumber(bal)
end

local new_bal = bal - deduct
redis.call('SET', balance_key, new_bal)

local cur_conc = tonumber(redis.call('GET', conc_key) or '0')
if cur_conc > 0 then
    redis.call('DECR', conc_key)
end

return new_bal
"""


class QuotaEngine:
    def __init__(self):
        self.client = redis.Redis.from_url(REDIS_URL, decode_responses=True)
        self._acquire = self.client.register_script(LUA_ACQUIRE_SLOT)
        self._settle = self.client.register_script(LUA_SETTLE_TOKENS)

    @staticmethod
    def _keys(user_id: str):
        return f"dt:bal:{user_id}", f"dt:conc:{user_id}"

    def sync_balance(self, user_id: str, balance: int):
        bal_key, _ = self._keys(user_id)
        self.client.set(bal_key, int(balance))

    def check_and_acquire(self, user_id: str, db_balance: int, max_conc: int, acquire_slot: bool = False):
        bal_key, conc_key = self._keys(user_id)
        if not acquire_slot:
            bal = self.client.get(bal_key)
            if bal is None:
                self.client.set(bal_key, int(db_balance))
                bal = db_balance
            else:
                bal = int(bal)
            return (bal > 0), bal, ("OK" if bal > 0 else "INSUFFICIENT_BALANCE")

        allowed, bal, reason = self._acquire(keys=[bal_key, conc_key], args=[max_conc, db_balance])
        return bool(allowed), int(bal), str(reason)

    def settle(self, user_id: str, weighted_tokens: int, db_balance: int) -> int:
        bal_key, conc_key = self._keys(user_id)
        new_bal = self._settle(keys=[bal_key, conc_key], args=[int(weighted_tokens), int(db_balance)])
        return int(new_bal)

    def release_slot_on_error(self, user_id: str):
        _, conc_key = self._keys(user_id)
        cur = self.client.get(conc_key)
        if cur and int(cur) > 0:
            self.client.decr(conc_key)


quota_engine = QuotaEngine()
