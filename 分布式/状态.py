"""异步下单请求状态（Redis Hash）。

状态机：queued -> processing -> done / failed。
接口返回 request_id 后，前端轮询 GET /api/v2/orders/async/<request_id> 获取结果。
"""
import json
import time

from .配置 import settings
from .库存 import get_redis

PREFIX = "poc:status"


def key(request_id):
    return f"{PREFIX}:{str(request_id or '').strip()}"


def set_status(request_id, status, **fields):
    """写入状态与附加字段，并刷新 TTL。"""
    request_id = str(request_id or "").strip()
    if not request_id:
        return False
    r = get_redis()
    k = key(request_id)
    data = {"status": str(status), "updated_at": str(int(time.time()))}
    for name, value in fields.items():
        data[name] = json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else str(value)
    try:
        r.hset(k, mapping=data)
        r.expire(k, int(settings()["status_ttl"]))
        return True
    except Exception:
        return False


def get_status(request_id):
    """读取状态 dict；不存在返回 None。"""
    request_id = str(request_id or "").strip()
    if not request_id:
        return None
    try:
        raw = get_redis().hgetall(key(request_id))
    except Exception:
        return None
    if not raw:
        return None
    out = {}
    for k, v in raw.items():
        if k in ("order_ids", "error_detail"):
            try:
                out[k] = json.loads(v)
            except Exception:
                out[k] = v
        else:
            out[k] = v
    out["request_id"] = request_id
    return out


def exists(request_id):
    """用于幂等判断。"""
    try:
        return bool(get_redis().exists(key(request_id)))
    except Exception:
        return False
