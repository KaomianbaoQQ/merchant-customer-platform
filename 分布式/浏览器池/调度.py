"""任务调度：分片入队 / 租约下发 / 双副本仲裁 / 抽检 / 结果缓存。

角色分工：
    · 本模块只认 Redis，不认 HTTP —— 谁来取任务、谁来交结果由接口层负责
    · 网关（分布/server.js）主动来拉，所以这里是「拉模式」，不需要长连接
    · 每个分片默认派 2 个副本给 2 台不同的机器，两份结果哈希一致才采纳

状态都在 Redis 里，进程重启不会丢队列：
    pool:queue               待领任务（list，元素 task_id|replica）
    pool:task:<id>           任务正文（分片数据，副本共享同一份）
    pool:workers:<id>        领过这个任务的机器集合（防止同一台机器算两个副本）
    pool:lease:<id>:<rep>    副本租约，值是该副本的持有者
    pool:result:<id>:<rep>   副本结果
    pool:accepted:<id>       已采纳标记（防止重复合并进缓存）
    pool:deadline            超时重派用的 zset（score 为到期时间戳）
    pool:cache:k1            预计算缓存
    pool:meta                计数
"""
import hashlib
import json
import time

from . import 内核, 协议
from .配置 import settings
from .. import 状态  # 复用 RedisUnavailable 语义
from ..库存 import get_redis

QUEUE = "pool:queue"
TASK = "pool:task:%s"
WORKERS = "pool:workers:%s"
LEASE = "pool:lease:%s:%s"
RESULT = "pool:result:%s:%s"
ACCEPTED = "pool:accepted:%s"
DEADLINE = "pool:deadline"
CACHE = "pool:cache:%s"
META = "pool:meta"


def _rid(raw):
    task_id, _, replica = str(raw or "").partition("|")
    return task_id, replica or "0"


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(obj):
    return hashlib.sha256(_canonical(obj).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# 入队
# --------------------------------------------------------------------------

def seed(tasks, expected_total=None):
    """把一批分片放进队列，每个分片按 redundancy 生成副本。

    tasks: [{"task_id": str, "payload": dict, "replicas": int}]
    返回 (是否成功, 提示, 入队副本数)。
    """
    cfg = settings()
    if not cfg["enabled"]:
        return False, "浏览器计算池未启用", 0

    r = get_redis()
    total = 0
    now = time.time()
    window = max(60, int(cfg["lease_ttl"]) * 4)
    try:
        for task in tasks or []:
            task_id = str(task.get("task_id") or "").strip()
            payload = task.get("payload")
            if not task_id or not isinstance(payload, dict):
                continue
            replicas = max(1, int(task.get("replicas") or cfg["redundancy"]))
            r.set(TASK % task_id, json.dumps(payload, ensure_ascii=False),
                  ex=window * 6)
            r.delete(WORKERS % task_id)
            for replica in range(replicas):
                r.rpush(QUEUE, f"{task_id}|{replica}")
                r.zadd(DEADLINE, {f"{task_id}|{replica}": now + window})
                total += 1
        r.hset(META, mapping={
            "total": str(int(expected_total if expected_total is not None else len(tasks or []))),
            "enqueued": str(total),
            "seeded_at": str(int(now)),
        })
        r.hset(META, "done", "0")
        r.hset(META, "conflict", "0")
        r.hset(META, "rejected", "0")
        return True, f"已入队 {total} 个副本", total
    except Exception as exc:
        raise 状态.RedisUnavailable(f"任务入队失败，Redis 不可达：{exc}") from exc


# --------------------------------------------------------------------------
# 下发
# --------------------------------------------------------------------------

def pull(worker_id, slots=1):
    """给某台机器派任务。返回信封列表（已签名）。

    同一台机器不重复领同一个任务的两个副本：否则两份结果必然相同，
    冗余校验就失去意义（只剩抽检一层）。队列里遇到自己的任务就放回队尾。
    """
    worker_id = str(worker_id or "").strip()
    if not worker_id:
        return []
    cfg = settings()
    lease_ttl = max(10, int(cfg["lease_ttl"]))
    r = get_redis()

    out = []
    for _ in range(max(1, min(int(slots or 1), 8))):
        picked = None
        deferred = []
        for _try in range(16):
            raw = r.lpop(QUEUE)
            if not raw:
                break
            task_id, replica = _rid(raw)
            if not task_id:
                continue
            # 同一台机器不领同一任务的第二个副本
            if r.sismember(WORKERS % task_id, worker_id):
                deferred.append(raw)
                continue
            # 已经被别的机器攥着（维护循环重派和正常派发撞车）
            holder = r.get(LEASE % (task_id, replica))
            if holder and str(holder) != worker_id:
                deferred.append(raw)
                continue
            picked = (task_id, replica)
            break
        # 暂时领不了的放回队尾，保证队列里后面的任务不被这一条堵住
        if deferred:
            r.rpush(QUEUE, *deferred)
        if picked is None:
            break

        task_id, replica = picked
        raw_payload = r.get(TASK % task_id)
        if not raw_payload:
            continue
        try:
            payload = json.loads(raw_payload)
        except Exception:
            continue

        r.sadd(WORKERS % task_id, worker_id)
        r.expire(WORKERS % task_id, lease_ttl * 20)
        r.set(LEASE % (task_id, replica), worker_id, ex=lease_ttl)

        task = dict(payload)
        task["task_id"] = task_id
        task["replica"] = int(replica)
        out.append(协议.build_envelope(task))
    return out


# --------------------------------------------------------------------------
# 结果
# --------------------------------------------------------------------------

def _merge_cache(task_id, users, total_shards):
    """把一个分片的结果合并进缓存。分片之间顾客不重叠，所以直接 update。"""
    cfg = settings()
    r = get_redis()
    key = CACHE % "k1"
    try:
        cur = json.loads(r.get(key) or "{}")
    except Exception:
        cur = {}
    bucket = cur.setdefault("users", {})
    bucket.update(users or {})
    cur["at"] = int(time.time())
    cur["tasks_done"] = int(cur.get("tasks_done") or 0) + 1
    if total_shards is not None:
        cur["tasks_total"] = int(total_shards)
    r.set(key, json.dumps(cur, ensure_ascii=False), ex=max(60, int(cfg["cache_ttl"])))
    return len(bucket)


def submit(task_id, replica, worker_id, output, elapsed_ms=0):
    """收一份副本结果，凑齐两份就做仲裁。

    返回 {"ok": bool, "state": "pending|accepted|conflict|rejected|expired", "error": str}
    """
    task_id = str(task_id or "").strip()
    replica = str(replica or "0")
    if not task_id:
        return {"ok": False, "state": "rejected", "error": "缺少 task_id"}

    r = get_redis()
    raw_payload = r.get(TASK % task_id)
    if not raw_payload:
        return {"ok": False, "state": "expired", "error": "任务已过期"}
    try:
        payload = json.loads(raw_payload)
    except Exception:
        return {"ok": False, "state": "expired", "error": "任务正文损坏"}

    ok, msg = 协议.validate_output(payload, output)
    if not ok:
        try:
            r.hincrby(META, "rejected", 1)
        except Exception:
            pass
        return {"ok": False, "state": "rejected", "error": msg}

    record = {
        "hash": _digest(output),
        "output": output,
        "worker": str(worker_id or ""),
        "elapsed_ms": int(elapsed_ms or 0),
        "at": int(time.time()),
    }
    r.set(RESULT % (task_id, replica), json.dumps(record, ensure_ascii=False),
          ex=max(120, int(settings()["lease_ttl"]) * 10))
    r.delete(LEASE % (task_id, replica))
    r.zrem(DEADLINE, f"{task_id}|{replica}")

    return _decide(task_id, payload)


def _decide(task_id, payload):
    """凑齐副本就仲裁。redundancy=1 时第一份结果直接采纳。"""
    r = get_redis()
    first = r.get(RESULT % (task_id, "0"))
    if not first:
        return {"ok": True, "state": "pending", "error": ""}

    need = max(1, int(settings()["redundancy"]))
    if need <= 1:
        try:
            users = json.loads(first)["output"]
        except Exception:
            return {"ok": False, "state": "rejected", "error": "结果损坏"}
        if r.set(ACCEPTED % task_id, "1", nx=True, ex=3600):
            _accept(task_id, payload, users)
        return {"ok": True, "state": "accepted", "error": ""}

    second = r.get(RESULT % (task_id, "1"))
    if not second:
        return {"ok": True, "state": "pending", "error": ""}

    try:
        a = json.loads(first)
        b = json.loads(second)
    except Exception:
        return {"ok": False, "state": "rejected", "error": "结果损坏"}

    if a["hash"] == b["hash"]:
        # 两份独立机器算出同一个哈希：采纳
        if r.set(ACCEPTED % task_id, "1", nx=True, ex=3600):
            _accept(task_id, payload, a["output"])
        return {"ok": True, "state": "accepted", "error": ""}

    # 两份不一致：不猜谁对，服务器自己重算一遍作为仲裁
    try:
        r.hincrby(META, "conflict", 1)
    except Exception:
        pass
    try:
        truth = {"users": 内核.score_shard(payload)}
    except Exception as exc:
        return {"ok": False, "state": "conflict", "error": f"仲裁重算失败：{exc}"}
    if r.set(ACCEPTED % task_id, "conflict", nx=True, ex=3600):
        _accept(task_id, payload, truth)
    return {"ok": True, "state": "conflict", "error": "两副本不一致，已由服务器仲裁"}


def _accept(task_id, payload, users):
    shards = int(payload.get("shards") or 0) or None
    try:
        _merge_cache(task_id, users, shards)
        get_redis().hincrby(META, "done", 1)
    except Exception:
        pass


# --------------------------------------------------------------------------
# 维护：超时重派 + 抽检
# --------------------------------------------------------------------------

def maintenance():
    """把超时没回结果的副本重新入队，并对已完成任务做抽检。"""
    r = get_redis()
    now = time.time()
    window = max(60, int(settings()["lease_ttl"]) * 4)
    requeued = 0

    try:
        expired = r.zrangebyscore(DEADLINE, 0, now, start=0, num=200)
    except Exception:
        return {"requeued": 0, "checked": 0, "bad": 0}

    for raw in expired or []:
        task_id, replica = _rid(raw)
        if not task_id:
            r.zrem(DEADLINE, raw)
            continue
        if r.exists(RESULT % (task_id, replica)) or r.exists(ACCEPTED % task_id):
            r.zrem(DEADLINE, raw)
            continue
        if not r.exists(TASK % task_id):
            r.zrem(DEADLINE, raw)
            continue
        r.rpush(QUEUE, f"{task_id}|{replica}")
        r.zadd(DEADLINE, {raw: now + window})
        requeued += 1

    checked, bad = _spot_check(settings())
    return {"requeued": requeued, "checked": checked, "bad": bad}


def _spot_check(cfg):
    """按比例挑已采纳的任务重算，抓系统性作弊。

    放在维护循环里而不是收结果的请求里：这里重算慢一点没关系，
    收结果的口子必须快，否则会拖垮网关。
    """
    rate = float(cfg.get("spot_check_rate") or 0)
    if rate <= 0:
        return 0, 0
    r = get_redis()
    try:
        done = int(r.hget(META, "done") or 0)
        checked = int(r.hget(META, "checked") or 0)
    except Exception:
        return 0, 0
    if done <= checked:
        return 0, 0

    # 抽样间隔：rate=0.05 时每 20 个完成抽 1 个
    step = max(1, int(round(1.0 / rate)))
    bad = 0
    tries = 0
    while checked < done and tries < 2:
        idx = checked + step
        if idx > done:
            break
        r.hset(META, "checked", str(idx))
        checked = idx
        tries += 1
        task_id = _pick_accepted()
        if not task_id:
            continue
        # 仲裁过的任务，副本 0 本来就是错的那一份，别拿来当作弊证据
        if str(r.get(ACCEPTED % task_id) or "") == "conflict":
            continue
        try:
            payload = json.loads(r.get(TASK % task_id) or "null")
            if not payload:
                continue
            truth = {"users": 内核.score_shard(payload)}
            record = json.loads(r.get(RESULT % (task_id, "0")) or "null")
            if record and record.get("hash") != _digest(truth):
                bad += 1
                r.hincrby(META, "spot_bad", 1)
        except Exception:
            continue
    return tries, bad


def _pick_accepted():
    """从已采纳任务里随机取一个（抽样用）。"""
    r = get_redis()
    cursor = 0
    found = []
    try:
        cursor, keys = r.scan(cursor, match="pool:accepted:*", count=50)
        found = [str(k).split("pool:accepted:", 1)[-1] for k in keys or []]
    except Exception:
        return ""
    if not found:
        return ""
    found.sort()
    return found[int(time.time()) % len(found)]


# --------------------------------------------------------------------------
# 查询
# --------------------------------------------------------------------------

def stats():
    """队列与计数快照（不含在线机器数，那个只有网关知道）。"""
    r = get_redis()
    out = {"ok": True}
    try:
        out["queue"] = int(r.llen(QUEUE) or 0)
        meta = r.hgetall(META) or {}
        for key in ("total", "enqueued", "done", "conflict", "rejected", "checked", "spot_bad"):
            out[key] = int(meta.get(key) or 0)
        out["cache_users"] = len((cache_read() or {}).get("users") or {})
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return out


def cache_read():
    try:
        raw = get_redis().get(CACHE % "k1")
        return json.loads(raw) if raw else None
    except Exception:
        return None


def cache_summary(k=30):
    """给平台分析页做对照：按概率倒序的前 k 条「顾客 × 商品」。"""
    cache = cache_read()
    if not cache:
        return None
    rows = []
    for uid, pairs in (cache.get("users") or {}).items():
        for pair in pairs or []:
            try:
                rows.append({"user_id": uid, "product_id": pair[0],
                             "prob": round(int(pair[1]) / 10000.0, 3)})
            except Exception:
                continue
    rows.sort(key=lambda r: (-r["prob"], r["user_id"], r["product_id"]))
    return {
        "available": True,
        "kernel": "purchase_score",
        "at": cache.get("at"),
        "users": len(cache.get("users") or {}),
        "tasks_done": cache.get("tasks_done"),
        "tasks_total": cache.get("tasks_total"),
        "top": rows[:k],
    }
