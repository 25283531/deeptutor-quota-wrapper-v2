"""批N3 管理配置页后端：供应商/模型/key、映射生成、倍率、测试连接。

安全口径（小江门槛 + 本批收紧）：
- key 只写：接口永不回显明文、尾 4 或指纹，只回 key_set 与更新时间；
  DB 只存密文，主密钥 ADMIN_CONFIG_MASTER_KEY 只经服务器 .env 注入、
  与 DB 分离（备份/轮换见 docs/ADMIN-CONFIG.md）。
- 加密：HMAC-SHA256 PRF-CTR + encrypt-then-MAC（随机 nonce、AAD 绑定
  供应商名），标准库实现，不新增依赖；主密钥经 HKDF 式 HMAC 派生
  enc/mac 子密钥。密文格式 v1.<nonce_b64>.<ct_b64>.<mac_b64>。
- 原子替换：生成 LiteLLM config 先写临时文件校验，再 os.replace；
  reload 端点已配置时失败回滚旧文件且不落库。未配置 reload 端点时
  如实降级为「已生成、待重启 LiteLLM 生效」，不宣称热重载。
- 测试连接 SSRF：仅 https（内网 http 须显式 allowlist 主机名），
  DNS 解析后逐 IP 校验公网，连接钉住已校验 IP（SNI/证书校验仍按
  原主机名），防 DNS rebinding TOCTOU；不跟随重定向、超时与响应
  大小上限、不回显 key。
- 倍率：改模型/功能倍率即时应用到 billing 进程并生成新
  pricing_version（历史快照不变）；持久化在配置表，重启时回载。
"""

import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import ssl
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

from . import config as cfg

class ConfigError(ValueError):
    pass


_CONTROL_RE = re.compile(r"[\x00-\x20\x7f]")


# ---------------- 主密钥与加解密 ----------------

_MASTER_MIN_LEN = 32


def master_key_configured() -> bool:
    key = (cfg.ADMIN_CONFIG_MASTER_KEY or "").strip()
    return bool(key) and len(key) >= _MASTER_MIN_LEN \
        and not cfg.is_placeholder_value(key)


def _derive(label: bytes) -> bytes:
    master = (cfg.ADMIN_CONFIG_MASTER_KEY or "").strip().encode()
    return hmac.new(master, b"dt-admin-config-v1:" + label,
                    hashlib.sha256).digest()


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(enc_key, nonce + counter.to_bytes(4, "big"),
                        hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def encrypt_secret(plaintext: str, aad: str) -> str:
    if not master_key_configured():
        raise RuntimeError("ADMIN_CONFIG_MASTER_KEY 未配置或过弱")
    nonce = secrets.token_bytes(16)
    data = plaintext.encode()
    stream = _keystream(_derive(b"enc"), nonce, len(data))
    ct = bytes(a ^ b for a, b in zip(data, stream))
    mac = hmac.new(_derive(b"mac"),
                   aad.encode() + b"\x00" + nonce + ct,
                   hashlib.sha256).digest()
    enc = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
    return f"v1.{enc(nonce)}.{enc(ct)}.{enc(mac)}"


def _parse_token(token: str):
    parts = (token or "").split(".")
    if len(parts) != 4 or parts[0] != "v1":
        raise ValueError("密文格式不支持")
    dec = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    return dec(parts[1]), dec(parts[2]), dec(parts[3])


def verify_secret(token: str, aad: str) -> bool:
    """只验 MAC 不解密：主密钥轮换后旧密文在此判「须手工重填」。"""
    if not master_key_configured():
        return False
    try:
        nonce, ct, mac = _parse_token(token)
    except Exception:
        return False
    expect = hmac.new(_derive(b"mac"),
                      aad.encode() + b"\x00" + nonce + ct,
                      hashlib.sha256).digest()
    return hmac.compare_digest(mac, expect)


def decrypt_secret(token: str, aad: str) -> str:
    if not master_key_configured():
        raise RuntimeError("ADMIN_CONFIG_MASTER_KEY 未配置或过弱")
    nonce, ct, _mac = _parse_token(token)
    if not verify_secret(token, aad):
        raise ValueError("密文校验失败（主密钥不符或数据损坏）")
    stream = _keystream(_derive(b"enc"), nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, stream)).decode()


# ---- key 绑定 host（批N3 必修 1/7）：密文 AAD 绑定供应商名+api_base
# origin（scheme://host:port）；host 变更或旧格式无绑定时，旧 key
# 不得沿用（防把在用 key 带到新主机），须在管理页手工重填。
def secret_aad(name: str, origin: str) -> str:
    return f"{name}\x00{origin}"


def secret_needs_refill(meta, name: str, origin: str) -> bool:
    if not isinstance(meta, dict) or not meta.get("cipher"):
        return True
    if meta.get("host") != origin:
        return True
    return not verify_secret(meta["cipher"], secret_aad(name, origin))


def validate_provider_key(value) -> str:
    """供应商 key 格式：拒空白/控制字符（含 CRLF 头注入）。"""
    if not isinstance(value, str) or not value or len(value) > 4096 \
            or _CONTROL_RE.search(value):
        raise ConfigError("key 格式非法（不得含空白/控制字符）")
    return value


# ---------------- 配置结构与校验 ----------------

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")
DELIVERABLE = tuple(cfg.DELIVERABLE_MODELS.keys())  # tutor-fast/tutor-pro


def default_state() -> dict:
    return {
        "providers": [],
        "active_provider": "",
        "model_multipliers": dict(cfg.MODEL_MULTIPLIERS),
        "feature_multipliers": dict(cfg.FEATURE_MULTIPLIERS),
        "feature_min_tokens": dict(cfg.FEATURE_MIN_TOKENS),
    }


def _check_multiplier(value, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{label} 须为数值")
    num = float(value)
    if not math.isfinite(num) or num < 0.0001 or num > 100:
        raise ConfigError(f"{label} 须在 0.0001..100 之间")
    return num


def api_base_origin(parsed) -> str:
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{parsed.scheme}://{host}:{port}"


def validate_api_base(api_base: str):
    """校验 api_base 并返回 (归一化值, parsed, origin)。

    批N3 必修 5：拒 CRLF/控制字符/空白/反斜杠（头注入与解析歧义），
    端口须在 ADMIN_CONFIG_ALLOWED_PORTS 白名单（默认仅 443）；
    明文 http 仅 allowlist 主机。
    """
    raw = api_base if isinstance(api_base, str) else ""
    if _CONTROL_RE.search(raw) or "\\" in raw:
        raise ConfigError("api_base 非法（不得含空白/控制字符）")
    normalized = raw.strip().rstrip("/")
    parsed = urlparse(normalized)
    try:
        port = parsed.port
    except ValueError:
        raise ConfigError("api_base 端口非法")
    if parsed.scheme not in ("https", "http") or not parsed.hostname \
            or parsed.username or parsed.password \
            or parsed.query or parsed.fragment:
        raise ConfigError("api_base 非法（须 http(s) 且无凭据/查询串）")
    effective_port = port or (443 if parsed.scheme == "https" else 80)
    allowed_ports = getattr(cfg, "ADMIN_CONFIG_ALLOWED_PORTS", {443})
    if effective_port not in allowed_ports:
        raise ConfigError(
            f"api_base 端口 {effective_port} 不在白名单"
            f" {sorted(allowed_ports)}（ADMIN_CONFIG_ALLOWED_PORTS）")
    if parsed.scheme == "http" and parsed.hostname not in \
            cfg.ADMIN_CONFIG_TEST_ALLOW_HOSTS:
        raise ConfigError("api_base 明文 http 仅允许 allowlist 内网主机")
    _reject_private_host(parsed.hostname or "")
    return normalized, parsed, api_base_origin(parsed)


# 保存时即拒私网/元数据主机（复审必修）：api_base 落库后由
# LiteLLM 携 key 调用，指向内网/元数据即 SSRF+key 外带；
# 测试连接的 DNS 逐 IP 校验是第二层。内网供应商须显式
# allowlist 主机名才放行。域名解析结果不在保存时校验
# （DNS 临时故障不应挡保存、且解析可变），靠测试连接钉 IP
# 与 LiteLLM 侧网络隔离兜底，文档登记残余。
_PRIVATE_HOST_SUFFIXES = (".localhost", ".local", ".internal",
                          ".lan", ".home", ".intranet", ".corp")
_METADATA_HOSTS = {"metadata.google.internal", "metadata.goog",
                   "instance-data"}


def _reject_private_host(host: str) -> None:
    host_l = host.lower().rstrip(".")
    if host_l in cfg.ADMIN_CONFIG_TEST_ALLOW_HOSTS:
        return
    if host_l in _METADATA_HOSTS or host_l == "localhost" \
            or host_l.endswith(_PRIVATE_HOST_SUFFIXES):
        raise ConfigError(
            f"api_base 主机 {host_l} 为内网/元数据主机，拒绝保存"
            "（内网供应商须登记 ADMIN_CONFIG_TEST_ALLOW_HOSTS）")
    # IP 字面量（含 IPv6/转换地址）：非公网单播拒绝
    try:
        ip = ipaddress.ip_address(host_l)
    except ValueError:
        ip = None
    if ip is not None:
        if not _ip_is_public(host_l):
            raise ConfigError(
                f"api_base 主机 {host_l} 为非公网地址，拒绝保存"
                "（内网供应商须登记 ADMIN_CONFIG_TEST_ALLOW_HOSTS）")
        return
    # 非规范数字 IP 写法（十进制/十六进制/八进制/短写，如
    # 2130706433、0x7f000001、0177.0.0.1、127.1）：下游 HTTP
    # 客户端可能按 IP 解析绕过字面校验，一律拒绝。
    if re.fullmatch(r"(0[xX][0-9a-fA-F]+|\d+)(\.(0[xX][0-9a-fA-F]+|\d+))*",
                    host_l):
        raise ConfigError(
            f"api_base 主机 {host_l} 为非规范数字 IP 写法，拒绝保存")


def validate_state(raw) -> dict:
    """校验并归一化非密钥配置；不接受未知字段夹带（防注入）。"""
    if not isinstance(raw, dict):
        raise ConfigError("配置须为对象")
    providers_raw = raw.get("providers") or []
    if not isinstance(providers_raw, list) or len(providers_raw) > 20:
        raise ConfigError("providers 须为不超过 20 项的列表")
    providers: List[dict] = []
    seen = set()
    for item in providers_raw:
        if not isinstance(item, dict):
            raise ConfigError("provider 须为对象")
        name = str(item.get("name") or "").strip()
        if not _NAME_RE.match(name) or name in seen:
            raise ConfigError(f"供应商名非法或重复：{name!r}")
        seen.add(name)
        try:
            api_base, _parsed, _origin = validate_api_base(
                str(item.get("api_base") or ""))
        except ConfigError as exc:
            raise ConfigError(f"{name} {exc}")
        models_raw = item.get("models") or {}
        if not isinstance(models_raw, dict):
            raise ConfigError(f"{name} models 须为对象")
        models = {}
        for alias in DELIVERABLE:
            upstream = str(models_raw.get(alias) or "").strip()
            if not _MODEL_RE.match(upstream):
                raise ConfigError(f"{name} {alias} 上游模型名非法或缺失")
            models[alias] = upstream
        providers.append({"name": name, "api_base": api_base,
                          "models": models})
    active = str(raw.get("active_provider") or "").strip()
    if providers and active not in seen:
        raise ConfigError("active_provider 须为已登记供应商")
    if not providers and active:
        raise ConfigError("无供应商时 active_provider 须为空")

    def _mult_map(key, allowed):
        vals = raw.get(key) or {}
        if not isinstance(vals, dict):
            raise ConfigError(f"{key} 须为对象")
        out = {}
        for k in allowed:
            if k not in vals:
                raise ConfigError(f"{key} 缺 {k}")
            out[k] = _check_multiplier(vals[k], f"{key}.{k}")
        extra = set(vals) - set(allowed)
        if extra:
            raise ConfigError(f"{key} 含未登记项 {sorted(extra)}")
        return out

    model_mult = _mult_map("model_multipliers", DELIVERABLE)
    feat_mult = _mult_map("feature_multipliers", cfg.FEATURES)
    min_raw = raw.get("feature_min_tokens") or {}
    if not isinstance(min_raw, dict):
        raise ConfigError("feature_min_tokens 须为对象")
    feat_min = {}
    for k in cfg.FEATURES:
        v = min_raw.get(k)
        if isinstance(v, bool) or not isinstance(v, int) \
                or v < 0 or v > 1_000_000:
            raise ConfigError(f"feature_min_tokens.{k} 须为 0..1000000 整数")
        feat_min[k] = v
    if set(min_raw) - set(cfg.FEATURES):
        raise ConfigError("feature_min_tokens 含未登记功能")
    # 敞口守卫：倍率上调后单用户最坏敞口不得超上限（与启动守卫同口径）
    max_conc = max(p.max_concurrency for p in cfg.TIER_POLICIES.values())
    exposure = int(max_conc * cfg.MAX_SINGLE_REQUEST_OUTPUT_TOKENS
                   * max(model_mult.values()) * max(feat_mult.values()))
    if exposure > cfg.MAX_EXPOSURE_TOKENS_PER_USER:
        raise ConfigError(
            f"倍率组合敞口 {exposure} 超上限 "
            f"{cfg.MAX_EXPOSURE_TOKENS_PER_USER}，请下调倍率")
    return {
        "providers": providers,
        "active_provider": active,
        "model_multipliers": model_mult,
        "feature_multipliers": feat_mult,
        "feature_min_tokens": feat_min,
    }


def apply_multipliers(state: dict) -> None:
    """倍率应用到 billing 进程（单 worker，重启回载持久化值）。

    只 update 不 clear（复审必修）：clear+update 之间有空窗，
    并发计费读到缺键会 KeyError/误判；validate_state 已保证
    三张表键集完整，update 逐键替换无空窗。调用方须在 DB
    commit 成功后才调用（管理页保存路径）。
    """
    cfg.MODEL_MULTIPLIERS.update(state["model_multipliers"])
    cfg.FEATURE_MULTIPLIERS.update(state["feature_multipliers"])
    cfg.FEATURE_MIN_TOKENS.update(state["feature_min_tokens"])


# ---------------- LiteLLM config 生成与原子替换 ----------------

# 生成文件标记：只有带标记的文件才允许被管理页覆盖/清空删除；
# 无标记的既有文件视为手维护的在用配置（如生产 SiliconFlow key
# 配置），迁移时拒绝覆盖、清空时不删除，须人工核对后处理。
GENERATED_MARKER = "# 由批N3 管理配置页生成"

def _yaml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_litellm_config(state: dict, api_key: str) -> str:
    """生成 LiteLLM config：仅 active 供应商的 tutor-fast/pro 映射。

    生成文件含明文 key（LiteLLM 需读），落共享卷且权限 0600，
    不进仓、不经接口回显；无 active 供应商时拒绝生成。
    """
    active = next((p for p in state["providers"]
                   if p["name"] == state["active_provider"]), None)
    if active is None:
        raise ConfigError("未设 active 供应商，不生成 LiteLLM config")
    lines = [
        GENERATED_MARKER + "，勿手改（下次保存覆盖）；含明文 key，权限 0600",
        "model_list:",
    ]
    for alias in DELIVERABLE:
        lines += [
            f"  - model_name: {_yaml_str(alias)}",
            "    litellm_params:",
            f"      model: {_yaml_str('openai/' + active['models'][alias])}",
            f"      api_base: {_yaml_str(active['api_base'])}",
            f"      api_key: {_yaml_str(api_key)}",
            "      stream_options:",
            "        include_usage: true",
        ]
    lines += [
        "",
        "litellm_settings:",
        "  callbacks: quota_callback.proxy_handler_instance",
        "",
        "general_settings:",
        "  master_key: os.environ/LITELLM_MASTER_KEY",
        "",
    ]
    return "\n".join(lines)


def _ensure_private_dir(path: Path) -> None:
    """生成文件目录收紧 0700（批N3 必修 4）；默认落点为专用子目录，
    不收紧与 litellm 共用的卷根目录。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)


def is_generated_plaintext(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.readline().decode("utf-8", "replace") \
                .startswith(GENERATED_MARKER)
    except OSError:
        return False


def delete_generated_plaintext(path: Path):
    """清空 key 时删除生成明文（必修 4）。

    返回 (状态, 旧内容)：deleted=已删带标记文件（旧内容供回滚）、
    absent=本无文件、external=无标记在用配置未动（不覆盖/不删
    生产在用 key 配置，须人工处理）。
    """
    if not path.exists():
        return "absent", None
    if not is_generated_plaintext(path):
        return "external", None
    old = path.read_bytes()
    path.unlink()
    if path.parent.exists():
        os.chmod(path.parent, 0o700)
    return "deleted", old


def atomic_write(path: Path, content: str) -> Optional[bytes]:
    """原子替换并返回旧内容（无旧文件为 None），失败不留半成品。"""
    _ensure_private_dir(path)
    old = path.read_bytes() if path.exists() else None
    tmp = path.with_name(path.name + f".tmp-{secrets.token_hex(4)}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        if tmp.exists():
            tmp.unlink()
    return old


def restore_file(path: Path, old: Optional[bytes]) -> None:
    if old is None:
        if path.exists():
            path.unlink()
        if path.parent.exists():
            os.chmod(path.parent, 0o700)
    else:
        atomic_write(path, old.decode())


# ---------------- CSRF（写操作须先取 token） ----------------

_csrf_lock = threading.Lock()
_csrf_tokens: Dict[str, float] = {}
CSRF_TTL_SECONDS = 1800


def issue_csrf_token(now: Optional[float] = None) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time() if now is None else now
    with _csrf_lock:
        expired = [t for t, exp in _csrf_tokens.items() if exp <= now]
        for t in expired:
            del _csrf_tokens[t]
        _csrf_tokens[token] = now + CSRF_TTL_SECONDS
    return token


def verify_csrf_token(token: Optional[str],
                      now: Optional[float] = None) -> bool:
    if not token:
        return False
    now = time.time() if now is None else now
    with _csrf_lock:
        exp = _csrf_tokens.get(token)
    return bool(exp and exp > now)


# ---------------- 测试连接（SSRF 防护） ----------------

def _resolve_host(host: str, port: int) -> List[str]:
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    ips = []
    for info in infos:
        ip = info[4][0]
        if ip not in ips:
            ips.append(ip)
    return ips


# NAT64 well-known / local-use 前缀：内嵌 IPv4 决定真实目标，
# 64:ff9b::a00:1 之类 is_global=True 也须按内嵌私网拒绝。
_NAT64_NETWORKS = (ipaddress.ip_network("64:ff9b::/96"),
                   ipaddress.ip_network("64:ff9b:1::/48"))


def _embedded_ipv4(ip):
    """取出 IPv6 转换地址内嵌的 IPv4（mapped/6to4/Teredo/NAT64）。"""
    if not isinstance(ip, ipaddress.IPv6Address):
        return None
    for embedded in (ip.ipv4_mapped, ip.sixtofour, ip.teredo):
        if embedded is not None:
            # teredo 返回 (server, client)，真实目标为 client
            return embedded[1] if isinstance(embedded, tuple) else embedded
    for network in _NAT64_NETWORKS:
        if ip in network:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def _ip_is_public(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    embedded = _embedded_ipv4(ip)
    if embedded is not None:
        return _ip_is_public(str(embedded))
    # is_global 单独不够：组播/NAT64 等 is_global=True 仍非公网单播；
    # 私网/回环/链路本地（含云元数据 169.254.169.254）/保留/
    # 未指定/CGNAT/文档段一律拒绝，只放行公网单播。
    return bool(ip.is_global and not ip.is_private
                and not ip.is_multicast and not ip.is_loopback
                and not ip.is_link_local and not ip.is_reserved
                and not ip.is_unspecified
                and not getattr(ip, "is_site_local", False))


def _pinned_get(host: str, ip: str, port: int, use_tls: bool,
                path: str, api_key: str, timeout: float = 5.0,
                max_bytes: int = 65536) -> Tuple[int, bytes]:
    """钉住已校验 IP 发 GET；TLS SNI/证书校验仍按原主机名。"""
    # 纵深防御：host/path/key 任一含 CRLF/控制字符即拒（头注入）
    for value in (host, path, api_key):
        if _CONTROL_RE.search(value or ""):
            raise ConfigError("请求含控制字符，拒绝")
    sock = socket.create_connection((ip, port), timeout=timeout)
    try:
        if use_tls:
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=host)
        host_header = host if port in (80, 443) else f"{host}:{port}"
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {host_header}\r\n"
            f"Authorization: Bearer {api_key}\r\n"
            "Accept: application/json\r\nConnection: close\r\n\r\n"
        )
        sock.sendall(req.encode())
        chunks = []
        total = 0
        while total <= max_bytes:
            chunk = sock.recv(8192)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        raw = b"".join(chunks)[:max_bytes]
    finally:
        sock.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    m = re.match(r"HTTP/\d\.\d (\d{3})", status_line)
    if not m:
        raise ConfigError("上游响应非法")
    return int(m.group(1)), body


def test_connection(api_base: str, api_key: str,
                    resolver=None, getter=None) -> dict:
    """GET {api_base}/models 验连通与 key；不回显 key/响应正文。

    端口白名单与 CRLF 拒绝在 validate_api_base（必修 5）。
    """
    validate_provider_key(api_key)
    _normalized, parsed, _origin = validate_api_base(api_base or "")
    host = parsed.hostname or ""
    allowlisted = host in cfg.ADMIN_CONFIG_TEST_ALLOW_HOSTS
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ips = (resolver or _resolve_host)(host, port)
    if not ips:
        raise ConfigError("域名解析无结果")
    if not allowlisted:
        for ip in ips:
            if not _ip_is_public(ip):
                raise ConfigError("目标解析到非公网地址，拒绝（SSRF 防护）")
    path = (parsed.path.rstrip("/") or "") + "/models"
    status, _body = (getter or _pinned_get)(
        host, ips[0], port, parsed.scheme == "https", path, api_key)
    return {"ok": 200 <= status < 300, "status_code": status,
            "host": host}
