"""IP 风险判定：来源真实性 + IP 画像 + 行为异常。

接入点：后端/access_control.py 的 before() / after()。
设计原则：
  * 白名单（本机 / 内网 / 配置）完全放行，保证仿真压测不受影响；
  * 来源伪造、黑名单、行为爆破为硬风险；代理 / VPN / IDC 只记不拦；
  * 外部 IP 查询失败一律 fail-open，不因第三方故障阻断正常用户；
  * mode=observe 只记录不拦截，确认误杀率后再切 enforce。

对外接口：
    evaluate(ip, identity=None, path="", method="", user_id_hint="", headers=None) -> Decision
    record_login_failure(ip)
    Decision(action, reasons)   action: allow / challenge / block
"""
from __future__ import annotations

import ipaddress
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field

from 公共 import app_config
from .查询 import query_ip

_DEFAULTS = {
    "enabled": True,
    "mode": "observe",
    "whitelist": [
        "127.0.0.0/8", "::1", "10.0.0.0/8", "172.16.0.0/12",
        "192.168.0.0/16", "169.254.0.0/16", "fc00::/7", "fe80::/10",
    ],
    "blacklist": [],
    "block_proxy": False,
    "query_ip": True,
    "max_login_fail_per_10min": 10,
    "max_register_per_hour": 20,
    "max_orders_per_min": 30,
    "max_accounts_per_ip_per_hour": 20,
    "max_user_lookup_per_min": 20,
}

_lock = threading.Lock()
_EVENTS = defaultdict(deque)          # (kind, ip) -> deque(timestamp)
_ACCOUNTS = defaultdict(dict)         # ip -> {user_id: last_seen_ts}
_LOOKUPS = defaultdict(deque)         # ip -> deque((ts, user_id))
_COUNTRIES = defaultdict(deque)       # user_id -> deque((ts, country_code))


@dataclass
class Decision:
    action: str = "allow"
    reasons: list = field(default_factory=list)

    def note(self):
        return ",".join(self.reasons) if self.reasons else ""


def _cfg():
    out = dict(_DEFAULTS)
    for key in _DEFAULTS:
        val = app_config.get("ip_guard." + key, None)
        if val is not None:
            out[key] = val
    out["enabled"] = str(out["enabled"]).strip().lower() not in ("false", "0", "no", "off")
    out["block_proxy"] = str(out["block_proxy"]).strip().lower() in ("true", "1", "yes", "on")
    out["query_ip"] = str(out["query_ip"]).strip().lower() not in ("false", "0", "no", "off")
    out["mode"] = str(out["mode"] or "observe").strip().lower()
    for key in ("max_login_fail_per_10min", "max_register_per_hour", "max_orders_per_min",
                "max_accounts_per_ip_per_hour", "max_user_lookup_per_min"):
        try:
            out[key] = int(out[key])
        except (TypeError, ValueError):
            out[key] = _DEFAULTS[key]
    return out


def _networks(items):
    nets = []
    for raw in items or []:
        try:
            nets.append(ipaddress.ip_network(str(raw).strip(), strict=False))
        except ValueError:
            continue
    return nets


def _addr(ip):
    try:
        return ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return None


def _in_networks(addr, nets):
    if addr is None:
        return False
    return any(addr in net for net in nets)


def _header_ips(headers):
    """从代理头里解析候选 IP；返回 [(头名, IP 字符串), ...]。"""
    out = []
    if not headers:
        return out
    for name in ("Cf-Connecting-Ip", "X-Real-Ip", "X-Forwarded-For"):
        raw = headers.get(name)
        if not raw:
            continue
        value = str(raw).split(",")[0].strip()
        if value:
            out.append((name, value))
    return out


def _header_conflict(headers, current):
    """代理头互相矛盾，或与实际解析出的 IP 不一致。"""
    values = _header_ips(headers)
    parsed = set()
    for _, value in values:
        addr = _addr(value)
        if addr is not None:
            parsed.add(str(addr))
    if len(parsed) > 1:
        return True
    if current is not None and parsed and str(current) not in parsed:
        return True
    return False


def _hit(key, limit, window, now):
    """记录一次事件并判断是否超过阈值。"""
    if limit <= 0:
        return False
    with _lock:
        q = _EVENTS[key]
        while q and q[0] <= now - window:
            q.popleft()
        q.append(now)
        if len(_EVENTS) > 20000:
            for k in [k for k, v in _EVENTS.items() if not v or v[-1] < now - 86400]:
                _EVENTS.pop(k, None)
        return len(q) >= limit


def _count(key, window, now):
    """只读统计窗口内事件数，不新增计数。"""
    q = _EVENTS.get(key) or ()
    return sum(1 for ts in q if ts > now - window)


def record_login_failure(ip):
    """在 after() 里按响应结果记录登录失败，供爆破规则使用。"""
    if not ip:
        return
    _hit(("login_fail", str(ip)), 10 ** 9, 600, time.time())


def _record_account(ip, user_id, cfg, now):
    if not ip or not user_id:
        return False
    with _lock:
        bucket = _ACCOUNTS[str(ip)]
        for uid, ts in list(bucket.items()):
            if ts < now - 3600:
                bucket.pop(uid, None)
        bucket[str(user_id)] = now
        if len(_ACCOUNTS) > 20000:
            for k in [k for k, v in _ACCOUNTS.items() if not v]:
                _ACCOUNTS.pop(k, None)
        return len(bucket) >= cfg["max_accounts_per_ip_per_hour"]


def _record_lookup(ip, user_id, cfg, now):
    if not ip or not user_id:
        return False
    with _lock:
        q = _LOOKUPS[str(ip)]
        while q and q[0][0] <= now - 60:
            q.popleft()
        q.append((now, str(user_id)))
        return len({uid for _, uid in q}) >= cfg["max_user_lookup_per_min"]


def _country_jump(user_id, country, now):
    """同一账号 5 分钟内出现在两个不同国家。"""
    if not user_id or not country:
        return False
    with _lock:
        q = _COUNTRIES[str(user_id)]
        while q and q[0][0] <= now - 300:
            q.popleft()
        before = {c for _, c in q}
        q.append((now, str(country)))
        return str(country) not in before and bool(before)


_IDC_HINTS = ("digitalocean", "amazon", "google cloud", "microsoft", "linode",
              "vultr", "ovh", "hetzner", "alibaba cloud", "tencent cloud")


def evaluate(ip, identity=None, path="", method="", user_id_hint="", headers=None):
    """判定一次请求的风险。返回 Decision(action, reasons)。"""
    decision = Decision()
    cfg = _cfg()
    if not cfg["enabled"] or not ip:
        return decision

    now = time.time()
    current = _addr(ip)
    whitelist = _networks(cfg["whitelist"])
    if _in_networks(current, whitelist):
        return decision  # 本机 / 内网：完全信任，压测不受影响

    hard = []
    soft = []

    # 1. 来源真实性
    if current is None:
        hard.append(("IP_INVALID", "high"))
    elif _header_conflict(headers, current):
        hard.append(("IP_HEADER_CONFLICT", "high"))
    headers_ips = _header_ips(headers)
    if headers_ips and current is not None and (
        current.is_private or current.is_loopback or current.is_link_local
    ):
        hard.append(("IP_SPOOFED_PRIVATE", "high"))

    # 2. 人工黑名单
    if _in_networks(current, _networks(cfg["blacklist"])):
        hard.append(("IP_BLACKLIST", "high"))

    # 3. IP 画像（软风险：默认只记不拦）
    if cfg["query_ip"] and current is not None and not current.is_private:
        try:
            profile = query_ip(str(current))
        except Exception:
            profile = None
        if profile and profile.get("ok"):
            if profile.get("proxy"):
                if cfg["block_proxy"]:
                    hard.append(("IP_PROXY", "high"))
                else:
                    soft.append(("IP_PROXY", "medium"))
            as_text = str(profile.get("as") or "").lower()
            if any(hint in as_text for hint in _IDC_HINTS):
                soft.append(("IP_IDC", "medium"))
            actor = str((identity or {}).get("id") or user_id_hint or "")
            if _country_jump(actor, profile.get("country_code"), now):
                hard.append(("IP_COUNTRY_JUMP", "high"))

    # 4. 行为异常
    key_ip = str(current or ip)
    is_login = str(path).startswith("/api/login") or str(path).startswith("/api/merchant/login")
    if is_login and _count(("login_fail", key_ip), 600, now) >= cfg["max_login_fail_per_10min"]:
        hard.append(("IP_LOGIN_BRUTE", "high"))
    if method == "POST" and str(path) == "/api/register":
        if _hit(("register", key_ip), cfg["max_register_per_hour"], 3600, now):
            hard.append(("IP_REGISTER_FLOOD", "high"))
    if method == "POST" and str(path) in ("/api/orders", "/api/orders/"):
        if _hit(("order", key_ip), cfg["max_orders_per_min"], 60, now):
            hard.append(("IP_ORDER_FLOOD", "high"))
    actor = str((identity or {}).get("id") or "")
    if _record_account(key_ip, actor, cfg, now):
        hard.append(("IP_ACCOUNT_FARM", "high"))
    if str(path) == "/api/orders" and method == "GET" and user_id_hint:
        if _record_lookup(key_ip, user_id_hint, cfg, now):
            hard.append(("IP_USER_ENUM", "high"))

    for code, level in soft + hard:
        decision.reasons.append(code + ":" + level)

    if cfg["mode"] != "enforce":
        return decision  # observe：只记录，不拦截

    if any(level == "high" for _, level in hard):
        decision.action = "block"
    elif sum(1 for _, level in hard if level == "medium") >= 3:
        decision.action = "challenge"
    return decision
