"""浏览器计算池配置。

读取 config.json 的 browser_pool 段，环境变量 KB_POOL_<字段名大写> 优先。

和 分布式/配置.py 保持同样的约定，但独立成一个段：浏览器池是旁路，
改它不应该影响订单链路。
"""
import json
import os

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_FILE = os.path.join(ROOT_DIR, "config.json")

DEFAULTS = {
    "enabled": True,
    # 分布/server.js 的地址（浏览器网关）。网关主动来拉任务，所以这里只是记录用途
    "gateway_url": "http://127.0.0.1:3000",
    # 网关与 Flask 之间的共享令牌，两边必须一致
    "token": "pool-dev-token",
    # 租约：一个分片副本被派给某台机器后，多久没回结果就重新派
    "lease_ttl": 60,
    # 每个分片派给几台机器，结果哈希一致才采纳
    "redundancy": 2,
    # 一次任务里包含多少个顾客（分片粒度）
    "shard_users": 200,
    # 每个顾客保留前几件商品
    "top_k": 20,
    # 预计算结果在 Redis 里保留多久（秒）
    "cache_ttl": 1800,
    # 抽检比例：服务器自己重算多少比例的分片
    "spot_check_rate": 0.05,
    # 签名密钥位数
    "signature_bits": 2048,
}

_BOOL = {"enabled"}
_INT = {"lease_ttl", "redundancy", "shard_users", "top_k", "cache_ttl", "signature_bits"}
_FLOAT = {"spot_check_rate"}


def settings():
    """返回合并后的配置 dict。"""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            raw = (json.load(f) or {}).get("browser_pool") or {}
    except Exception:
        raw = {}

    out = {}
    for key, default in DEFAULTS.items():
        env_name = "KB_POOL_" + key.upper()
        value = os.environ.get(env_name)
        if value in (None, ""):
            value = raw.get(key, default)

        if key in _BOOL:
            if isinstance(value, str):
                out[key] = value.strip().lower() not in ("false", "0", "no", "off", "")
            else:
                out[key] = bool(value)
        elif key in _INT:
            try:
                out[key] = int(value)
            except (TypeError, ValueError):
                out[key] = default
        elif key in _FLOAT:
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                out[key] = default
        else:
            out[key] = str(value)
    return out
