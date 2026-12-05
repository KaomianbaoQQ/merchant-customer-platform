"""主链路异步下单配置。

目标：顾客提交订单时只在独立缓存（Redis）里原子预占库存并入队，接口立即返回；
MySQL 落库由后台 Worker 慢慢做。库存看板 / 下单校验也只读缓存，请求链路不碰
数据库的行锁。

配置项（config.json 的 async_orders 段，可用环境变量 KB_ASYNC_ORDERS_<大写键名> 覆盖）：
    enabled             是否启用异步主链路（默认 true）
    redis_url           独立缓存地址；留空时复用 distributed.redis_url
    fallback_to_sync    缓存不可用时是否回退到原同步链路（默认 true）
    in_process_worker   Web 进程内是否启动后台落库线程（默认 true）
    batch_size            单次拉取消息数
    queue_poll_timeout_ms 队列拉取超时（毫秒）
    reserve_ttl           预占有效期（秒）
    cleanup_interval      过期预占清理周期（秒）
    poll_interval_ms      前端轮询落库状态的建议间隔（毫秒）
    poll_timeout_ms       前端轮询落库状态的建议总超时（毫秒）
"""
import json
import os

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(ROOT_DIR, "config.json")

DEFAULTS = {
    "enabled": True,
    "redis_url": "",
    "fallback_to_sync": True,
    "in_process_worker": True,
    "batch_size": 100,
    "queue_poll_timeout_ms": 500,
    "reserve_ttl": 900,
    "cleanup_interval": 30,
    "poll_interval_ms": 800,
    "poll_timeout_ms": 30000,
}

_BOOL_KEYS = {"enabled", "fallback_to_sync", "in_process_worker"}
_INT_KEYS = {"batch_size", "queue_poll_timeout_ms", "reserve_ttl", "cleanup_interval",
             "poll_interval_ms", "poll_timeout_ms"}


def settings():
    """返回合并后的配置 dict。"""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            raw = (json.load(f) or {}).get("async_orders") or {}
    except Exception:
        raw = {}

    out = {}
    for key, default in DEFAULTS.items():
        value = os.environ.get("KB_ASYNC_ORDERS_" + key.upper())
        if value in (None, ""):
            value = raw.get(key, default)
        if key in _BOOL_KEYS:
            if isinstance(value, str):
                out[key] = value.strip().lower() not in ("false", "0", "no", "off", "")
            else:
                out[key] = bool(value)
        elif key in _INT_KEYS:
            try:
                out[key] = int(value)
            except (TypeError, ValueError):
                out[key] = default
        else:
            out[key] = str(value or "")

    if not out["redis_url"]:
        try:
            from 分布式.配置 import settings as dist_settings
            out["redis_url"] = str(dist_settings()["redis_url"] or "")
        except Exception:
            pass
    return out


def enabled():
    return bool(settings()["enabled"])


def worker_enabled():
    return bool(settings()["enabled"] and settings()["in_process_worker"])
