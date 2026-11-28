"""异步下单请求状态（Redis Hash）。

状态机：queued -> processing -> done / failed。
接口返回 request_id 后，前端轮询 GET /api/v2/orders/async/<request_id> 获取结果。
"""
import json
import time

from .配置 import settings
from .库存 import get_redis

PREFIX = "poc:status"
CLAIM_PREFIX = "poc:claim"
NODE_PREFIX = "poc:node"


class RedisUnavailable(RuntimeError):
    """Redis 不可达（网络中断、容器出网被劫持、Redis 未启动）。

    必须与「锁已被别人持有」区分：前者若当作 False 返回，Worker 会跳过这条消息
    并提交位点，订单就静默丢了。调用方应当重试（或退出进程让容器重启、消息重投）。
    """


def key(request_id):
    return f"{PREFIX}:{str(request_id or '').strip()}"


def claim(request_id, owner, ttl=300):
    """原子抢占一条请求的处理权，供多节点 Worker 去重。

    返回 True 表示抢到；False 表示已被其它节点/进程处理中。
    锁带 TTL，Worker 崩溃后可由其他节点重新接管（at-least-once）。
    Redis 不可达时抛 RedisUnavailable，绝不返回 False（否则等于丢单）。
    """
    request_id = str(request_id or "").strip()
    if not request_id:
        return False
    k = f"{CLAIM_PREFIX}:{request_id}"
    try:
        return bool(get_redis().set(k, str(owner), nx=True, ex=max(30, int(ttl))))
    except Exception as exc:
        raise RedisUnavailable(f"抢占锁失败，Redis 不可达：{exc}") from exc


def release_claim(request_id, owner):
    """释放自己持有的处理权；owner 不匹配时不删，避免误放他人的锁。"""
    request_id = str(request_id or "").strip()
    if not request_id:
        return False
    k = f"{CLAIM_PREFIX}:{request_id}"
    try:
        r = get_redis()
        if str(r.get(k) or "") != str(owner):
            return False
        r.delete(k)
        return True
    except Exception:
        return False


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


def heartbeat(node, worker_id, processed=0, ttl=120):
    """上报 Worker 进程心跳，供集群状态查看。"""
    name = str(node or "").strip()
    if not name:
        return False
    k = f"{NODE_PREFIX}:{name}:{worker_id}"
    data = json.dumps({
        "node": name,
        "worker_id": str(worker_id),
        "processed": int(processed or 0),
        "updated_at": int(time.time()),
    }, ensure_ascii=False)
    try:
        get_redis().set(k, data, ex=max(30, int(ttl)))
        return True
    except Exception:
        return False


def nodes():
    """返回当前在线节点列表（按节点名聚合处理量）。"""
    out = {}
    try:
        r = get_redis()
        cursor = 0
        while True:
            cursor, keys = r.scan(cursor, match=f"{NODE_PREFIX}:*", count=200)
            for k in keys or []:
                raw = r.get(k)
                if not raw:
                    continue
                try:
                    info = json.loads(raw)
                except Exception:
                    continue
                name = str(info.get("node") or "")
                if not name:
                    continue
                item = out.setdefault(name, {"node": name, "workers": 0, "processed": 0,
                                             "updated_at": 0})
                item["workers"] += 1
                item["processed"] += int(info.get("processed") or 0)
                item["updated_at"] = max(item["updated_at"], int(info.get("updated_at") or 0))
            if cursor == 0:
                break
    except Exception:
        pass
    return sorted(out.values(), key=lambda x: x["node"])
