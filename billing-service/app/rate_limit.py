"""应用层速率限制（单进程滑动窗口计数器）。

当前 compose 中 billing-service 以单 worker 运行，进程内限速即可拦截
`/api/pay/create` 无限建单、管理接口爆破与回调刷量；多副本部署需在网关层
或改为共享 Redis 存储限速。规则按客户端 IP + 路由分组计数。
"""

import threading
import time
from collections import deque
from typing import Dict, Optional, Tuple

# (分组, 每窗口最大请求数, 窗口秒数)
RULES = {
    "notify": (300, 60),
    "pay": (30, 60),
    "admin": (60, 60),
    "vip": (120, 60),
    "page": (180, 60),
    "register": (10, 60),
}


def rule_for_path(path: str) -> Optional[str]:
    if not path:
        return None
    if path.startswith("/api/pay/notify/"):
        return "notify"
    if path in ("/api/pay/create", "/api/pay/resume", "/api/pay/mock_checkout"):
        return "pay"
    if path == "/api/register" or path.startswith("/api/register/"):
        return "register"
    if path.startswith("/api/admin/"):
        return "admin"
    if path.startswith("/api/vip/"):
        return "vip"
    if path in ("/vip", "/vip/widget.js", "/vip/vip.js", "/vip/vip.css"):
        return "page"
    return None


def client_ip_from_headers(
    headers: Dict[str, str], client_host: str = "",
    trusted_proxy_cidrs: str = "",
) -> str:
    """真实 IP 解析（批H2 受信代理链）：仅当直连来源在受信代理 CIDR 内
    才解析 X-Forwarded-For；从链尾向左剥离受信代理，首个非受信地址
    为真实 IP（客户端伪造的链首地址不生效）。直连来源非受信时忽略
    XFF，用直连地址。非法 IP 条目截断链解析（fail-closed 取直连）。"""
    import ipaddress

    direct = (client_host or "").strip()
    forwarded = headers.get("x-forwarded-for") or headers.get("X-Forwarded-For") or ""
    if not forwarded or not direct:
        return (direct or "unknown")[:64]

    def _trusted(ip_str: str) -> bool:
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        for item in (trusted_proxy_cidrs or "").split(","):
            item = item.strip()
            if not item:
                continue
            try:
                if "/" in item:
                    if ip in ipaddress.ip_network(item, strict=False):
                        return True
                elif ip == ipaddress.ip_address(item):
                    return True
            except ValueError:
                continue
        return False

    if not _trusted(direct):
        return direct[:64]
    chain = [part.strip() for part in forwarded.split(",") if part.strip()]
    # 链中任一非法条目：不可信，退回直连地址
    for entry in chain:
        try:
            ipaddress.ip_address(entry)
        except ValueError:
            return direct[:64]
    for entry in reversed(chain):
        if not _trusted(entry):
            return entry[:64]
    return chain[0][:64] if chain else direct[:64]


class RateLimiter:
    def __init__(self):
        self._hits: Dict[str, deque] = {}
        self._lock = threading.Lock()
        self._last_cleanup = time.monotonic()

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._last_cleanup = time.monotonic()

    def _cleanup(self, now: float) -> None:
        # 防止大量唯一 IP 撑爆内存：定期清理空队列
        if now - self._last_cleanup < 120:
            return
        self._last_cleanup = now
        for key in [k for k, q in self._hits.items() if not q or now - q[-1] > 3600]:
            self._hits.pop(key, None)

    def hit(self, key: str, limit: int, window_seconds: int) -> Tuple[bool, int]:
        """返回 (allowed, retry_after_seconds)。"""
        now = time.monotonic()
        with self._lock:
            self._cleanup(now)
            q = self._hits.get(key)
            if q is None:
                q = deque()
                self._hits[key] = q
            cutoff = now - window_seconds
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                wait = max(1, int(window_seconds - (now - q[0])) + 1)
                return False, wait
            q.append(now)
            return True, 0

    def check_request(self, method: str, path: str, client_ip: str) -> Tuple[bool, int, Optional[str]]:
        """按路由规则限流；GET/HEAD 页面与查询同样计入但共享宽松额度。"""
        group = rule_for_path(path)
        if not group:
            return True, 0, None
        limit, window = RULES[group]
        allowed, retry_after = self.hit(f"{group}:{client_ip}", limit, window)
        return allowed, retry_after, group


rate_limiter = RateLimiter()
