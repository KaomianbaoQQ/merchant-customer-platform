"""在线 IP 查询：ip-api.com 主源 + ipinfo.io 备源。

用法：
    python IP检测/查询.py                # 查询本机出口公网 IP
    python IP检测/查询.py 1.2.3.4        # 查询指定 IP
    python IP检测/查询.py 1.2.3.4 --json # 输出 JSON

也可在代码中调用：
    from IP检测 import query_ip
    result = query_ip("1.2.3.4")

说明：
  * 免费接口有频率限制（ip-api.com 约 45 次/分钟），模块内置 10 分钟内存缓存；
  * 不走系统 HTTP 代理，避免本机代理软件导致 localhost / 外网请求被拦截；
  * 只接受合法 IP 字面量，不接受域名，避免被当成开放代理使用。
"""
import argparse
import ipaddress
import json
import os
import sys
import threading
import time
from urllib.parse import quote

import requests

_PRIMARY = (
    "http://ip-api.com/json/{ip}?fields="
    "status,message,country,countryCode,regionName,city,zip,"
    "lat,lon,timezone,isp,org,as,query,proxy"
)
_FALLBACK = "https://ipinfo.io/{ip}/json"
_FALLBACK_SELF = "https://ipinfo.io/json"
_TIMEOUT = float(os.environ.get("IP_LOOKUP_TIMEOUT", "5") or 5)
_CACHE_TTL = int(os.environ.get("IP_LOOKUP_CACHE_TTL", "600") or 600)

_CACHE = {}
_lock = threading.Lock()


def _blank(ip, source):
    return {
        "ok": False,
        "ip": ip or "",
        "country": "",
        "country_code": "",
        "region": "",
        "city": "",
        "zip": "",
        "isp": "",
        "org": "",
        "as": "",
        "lat": None,
        "lon": None,
        "timezone": "",
        "proxy": False,
        "source": source,
        "cached": False,
        "error": None,
    }


def _get_json(url, timeout):
    """单次 HTTP GET；禁用系统代理，避免代理软件干扰。"""
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(
            url,
            timeout=timeout,
            headers={"User-Agent": "testmall-ip-check/1.0"},
        )
        response.raise_for_status()
        return response.json()


def _query_primary(ip, timeout):
    url = _PRIMARY.format(ip=quote(ip, safe=""))
    data = _get_json(url, timeout)
    if str(data.get("status") or "").lower() != "success":
        return None, data.get("message") or "主数据源查询失败"
    result = _blank(ip, "ip-api.com")
    result.update({
        "ok": True,
        "ip": str(data.get("query") or ip or ""),
        "country": data.get("country") or "",
        "country_code": data.get("countryCode") or "",
        "region": data.get("regionName") or "",
        "city": data.get("city") or "",
        "zip": data.get("zip") or "",
        "isp": data.get("isp") or "",
        "org": data.get("org") or "",
        "as": data.get("as") or "",
        "lat": data.get("lat"),
        "lon": data.get("lon"),
        "timezone": data.get("timezone") or "",
        "proxy": bool(data.get("proxy")),
        "error": None,
    })
    return result, None


def _query_fallback(ip, timeout):
    url = _FALLBACK.format(ip=quote(ip, safe="")) if ip else _FALLBACK_SELF
    data = _get_json(url, timeout)
    if data.get("error"):
        return None, str(data["error"])
    lat, lon = None, None
    loc = str(data.get("loc") or "")
    if "," in loc:
        lat, lon = [x.strip() for x in loc.split(",", 1)]
    result = _blank(ip, "ipinfo.io")
    result.update({
        "ok": True,
        "ip": str(data.get("ip") or ip or ""),
        "country": data.get("country") or "",
        "region": data.get("region") or "",
        "city": data.get("city") or "",
        "isp": data.get("org") or "",
        "lat": lat,
        "lon": lon,
        "timezone": data.get("timezone") or "",
        "error": None,
    })
    return result, None


def query_ip(ip=None, timeout=None, use_cache=True):
    """查询 IP 归属地。ip 为空时查询本机出口公网 IP。

    返回统一字典；网络/上游失败时 ok=False 并在 error 中说明原因，不抛异常。
    ip 非法（不是 IP 字面量）时抛 ValueError。
    """
    is_self = not ip
    target = "" if is_self else str(ip).strip()
    if target:
        try:
            ipaddress.ip_address(target)
        except ValueError as exc:
            raise ValueError(f"不是合法的 IP 地址：{target}") from exc

    timeout = float(timeout or _TIMEOUT)
    key = target or "self"
    if use_cache and _CACHE_TTL > 0:
        with _lock:
            hit = _CACHE.get(key)
            if hit and hit[1] > time.time():
                result = dict(hit[0])
                result["cached"] = True
                result["source"] = "cache:" + str(result.get("source") or "")
                return result

    errors = []
    for source in (_query_primary, _query_fallback):
        try:
            result, error = source(target, timeout)
            if result is not None:
                if use_cache and _CACHE_TTL > 0:
                    with _lock:
                        _CACHE[key] = (result, time.time() + _CACHE_TTL)
                return result
            errors.append(error or "未知错误")
        except Exception as exc:  # 网络异常 / 上游返回非 JSON，继续尝试备源
            errors.append(f"{type(exc).__name__}: {exc}")

    result = _blank(target, "none")
    result["error"] = "；".join(dict.fromkeys(errors)) or "查询失败"
    return result


def _print_human(result):
    labels = (
        ("IP", "ip"),
        ("国家/地区", "country"),
        ("省/州", "region"),
        ("城市", "city"),
        ("运营商", "isp"),
        ("组织", "org"),
        ("ASN", "as"),
        ("经纬度", None),
        ("时区", "timezone"),
        ("代理/VPN", "proxy"),
        ("数据源", "source"),
    )
    if not result.get("ok"):
        print(f"查询失败：{result.get('error')}")
        return
    for label, field in labels:
        if field is None:
            value = f"{result.get('lat')}, {result.get('lon')}" if result.get("lat") else ""
        else:
            value = result.get(field)
        if value in (None, "", False):
            continue
        print(f"{label}: {value}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="在线查询 IP 归属地")
    parser.add_argument("ip", nargs="?", default=None, help="要查询的 IP；不传则查询本机公网 IP")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")
    parser.add_argument("--timeout", type=float, default=None, help=f"超时秒数（默认 {_TIMEOUT}）")
    args = parser.parse_args(argv)

    try:
        result = query_ip(args.ip, timeout=args.timeout)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"查询异常：{exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
