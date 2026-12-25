"""测试用 FakeRedis（ZSET 租约语义）与 FakeAsyncClient（回调 HTTP 桩）。"""

import time


class FakeScript:
    """按源码特征模拟 quota_engine 的三段 Lua 脚本（ZSET 租约语义）。"""

    def __init__(self, redis_obj, src: str):
        self.redis = redis_obj
        self.src = src

    def __call__(self, keys=None, args=None):
        keys = keys or []
        args = args or []
        key = keys[0]
        zset = self.redis.zsets.setdefault(key, {})
        meta = self.redis.hashes.setdefault(keys[1], {}) if len(keys) > 1 else {}

        if "ZREMRANGEBYSCORE" in self.src:
            now_ms = int(args[0])
            max_conc = int(args[1])
            ttl_ms = int(args[2])
            lease_id = args[3]
            for member in [m for m, score in zset.items() if score <= now_ms]:
                del zset[member]
                meta.pop(member, None)
            if lease_id in zset:
                # 批H3：同 lease_id 重复 acquire 幂等，不重置 meta
                return [1, len(zset), "OK_IDEMPOTENT"]
            if len(zset) >= max_conc:
                return [0, len(zset), "CONCURRENCY_LIMIT"]
            zset[lease_id] = now_ms + ttl_ms
            self.redis.expires[key] = ttl_ms * 2
            meta[lease_id] = f"{now_ms}:0"
            return [1, len(zset), "OK"]

        if "ZREM" in self.src and "ZSCORE" not in self.src:
            lease_id = args[0]
            meta.pop(lease_id, None)
            if lease_id in zset:
                del zset[lease_id]
                return 1
            return 0

        if "ZSCORE" in self.src:
            lease_id = args[0]
            expire_at = int(args[1])
            ttl_ms = int(args[2])
            now_ms = int(args[3])
            max_lifetime_ms = int(args[4])
            max_refresh = int(args[5])
            if lease_id not in zset:
                return 0
            if zset[lease_id] <= now_ms:
                del zset[lease_id]
                meta.pop(lease_id, None)
                return 0
            created_ms, refreshes = zset[lease_id] - ttl_ms, 0
            if lease_id in meta:
                c, r = meta[lease_id].split(":")
                created_ms, refreshes = int(c), int(r)
            if now_ms - created_ms >= max_lifetime_ms or refreshes >= max_refresh:
                del zset[lease_id]
                meta.pop(lease_id, None)
                return -1
            zset[lease_id] = min(expire_at, created_ms + max_lifetime_ms)
            self.redis.expires[key] = ttl_ms * 2
            meta[lease_id] = f"{created_ms}:{refreshes + 1}"
            return 1

        raise AssertionError(f"unknown Lua script: {self.src[:40]}")


class FakeRedis:
    def __init__(self):
        self.zsets = {}
        self.hashes = {}
        self.expires = {}
        self.set_calls = []

    def register_script(self, src: str):
        return FakeScript(self, src)

    def ping(self) -> bool:
        return True

    # 旧版余额实现曾用 SET/GET/DECR；出现即视为回归失败
    def set(self, *args, **kwargs):
        self.set_calls.append(args)
        raise AssertionError("Redis SET must not be used for balances")

    def get(self, *args, **kwargs):
        raise AssertionError("Redis GET must not be used for balances")

    def decr(self, *args, **kwargs):
        raise AssertionError("Redis DECR must not be used for balances")


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self):
        return self._payload


class FakeAsyncClient:
    """替换 httpx.AsyncClient 的上下文管理器桩，记录调用并支持脚本化响应。"""

    scripted = []
    calls = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, json=None, headers=None, data=None, content=None):
        if json is None and content:
            import json as _json
            try:
                json = _json.loads(content.decode("utf-8"))
            except Exception:
                json = None
        FakeAsyncClient.calls.append(
            {"url": url, "json": json, "headers": headers or {}, "data": data,
             "content": content}
        )
        if FakeAsyncClient.scripted:
            nxt = FakeAsyncClient.scripted.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return FakeResponse(200, {"ok": True})

    @classmethod
    def reset(cls, scripted=None, calls=None):
        cls.scripted = list(scripted or [])
        cls.calls = [] if calls is None else calls


def now_ms() -> int:
    return int(time.time() * 1000)
