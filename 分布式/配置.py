"""分布式订单 POC 配置。

读取 config.json 的 distributed 段，并允许用环境变量覆盖。环境变量名统一为
KB_DIST_<字段名大写>，例如 KB_DIST_BACKEND、KB_DIST_STATUS_TTL。

backend 决定队列实现：redis（默认，复用库存所在的 Redis）或 kafka（可选）。
"""
import json
import os

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(ROOT_DIR, "config.json")

DEFAULTS = {
    "enabled": True,
    "backend": "redis",
    "redis_url": "redis://127.0.0.1:6379/0",
    "kafka_brokers": ["127.0.0.1:9092"],
    "topic": "poc.orders",
    "consumer_group": "poc-order-workers",
    "auto_offset_reset": "earliest",
    "status_ttl": 3600,
    "reservation_ttl": 900,
    "catalog_ttl": 30,
    "bypass_access_control": True,
    "batch_size": 200,
    "poll_timeout_ms": 1000,
    "producer_flush_seconds": 1,
}

_BOOL = {"enabled", "bypass_access_control"}
_INT = {"status_ttl", "reservation_ttl", "catalog_ttl", "batch_size",
        "poll_timeout_ms", "producer_flush_seconds"}


def settings():
    """返回合并后的配置 dict。"""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            raw = (json.load(f) or {}).get("distributed") or {}
    except Exception:
        raw = {}

    out = {}
    for key, default in DEFAULTS.items():
        env_name = "KB_DIST_" + key.upper()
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
        elif isinstance(default, list):
            if isinstance(value, str):
                out[key] = [x.strip() for x in value.split(",") if x.strip()]
            elif isinstance(value, (list, tuple)):
                out[key] = [str(x).strip() for x in value if str(x).strip()]
            else:
                out[key] = list(default)
        else:
            out[key] = str(value)
    return out
