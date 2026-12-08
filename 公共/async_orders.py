"""前台主链路异步下单：Redis 预占 -> 入队 -> 后台落库 -> 状态可查。

与 分布式/（压测 POC）的区别：
    POC 使用自己的 poc: 前缀、Kafka/Redis Streams 队列和 Worker 进程；
    本模块是前台 /api/orders 的默认链路，队列独立（mc:orders），Worker 可以
    随 Web 进程启动，也可以单独跑脚本，靠 Redis 抢占锁保证同一请求只落库一次。

状态机：
    queued -> processing -> done / failed
    预占记录在 公共/stock_cache.py 的 mc:resv:<rid> 中，落库成功后不删除，
    等支付确认 / 取消 / TTL 超时再结算，避免支付时找不到可确认的预占。
"""
import json
import os
import re
import threading
import time
import uuid

from .async_config import settings
from . import stock_cache

STREAM = "mc:orders"
GROUP = "mc-order-workers"
STATUS_PREFIX = "mc:order:"
CLAIM_PREFIX = "mc:claim:"
MARK_PREFIX = "mc:done:"
RESERVATION_ID_PREFIX = "A"  # 与本地同步预占 R / POC poc: 区分

REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CLAIM_TTL = 300
RECLAIM_IDLE_MS = 60000

_WORKER = None
_WORKER_LOCK = threading.Lock()


def normalization_id(rid):
    """接口暴露的 request_id -> 写进 cs.order.reservation_id 的值。"""
    return RESERVATION_ID_PREFIX + str(rid or "").strip()


def is_async_reservation(rid):
    """支付 / 取消链路用它判断该走缓存结算还是原数据库结算。"""
    value = str(rid or "")
    return value.startswith(RESERVATION_ID_PREFIX) and len(value) > 1


def new_request_id():
    return "A" + uuid.uuid4().hex[:20]


def valid_request_id(rid):
    return bool(REQUEST_ID_RE.match(str(rid or "").strip()))


# --------------------------------------------------------------------------
# 状态（Redis Hash）
# --------------------------------------------------------------------------
def status_key(rid):
    return STATUS_PREFIX + str(rid or "").strip()


def set_status(rid, status, **fields):
    rid = str(rid or "").strip()
    if not rid:
        return False
    data = {"status": str(status), "updated_at": str(int(time.time()))}
    for name, value in fields.items():
        data[name] = json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else str(value)
    try:
        r = stock_cache.get_redis()
        r.hset(status_key(rid), mapping=data)
        # 状态至少要活到预占 TTL 之后，前端晚点回来查也能看到结果
        ttl = max(3600, int(settings()["reserve_ttl"]) * 2)
        r.expire(status_key(rid), ttl)
        return True
    except Exception:
        return False


def get_status(rid):
    rid = str(rid or "").strip()
    if not rid:
        return None
    try:
        raw = stock_cache.get_redis().hgetall(status_key(rid))
    except Exception:
        return None
    if not raw:
        return None
    out = {}
    for key, value in raw.items():
        if key in ("order_ids", "lines", "error_detail"):
            try:
                out[key] = json.loads(value)
            except Exception:
                out[key] = value
        else:
            out[key] = value
    out["request_id"] = rid
    return out


def exists(rid):
    try:
        return bool(stock_cache.get_redis().exists(status_key(rid)))
    except Exception:
        return False


def claim(rid, owner):
    """抢占处理权。Redis 不可达时抛异常，不能当成「别人抢到了」而丢单。"""
    try:
        return bool(stock_cache.get_redis().set(
            CLAIM_PREFIX + str(rid), str(owner), nx=True, ex=CLAIM_TTL))
    except Exception as exc:
        raise RuntimeError(f"Redis 不可达，无法抢占订单：{exc}") from exc


_RELEASE_CLAIM_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


def release_claim(rid, owner):
    """原子比较并释放抢占锁，避免 TTL 过期后误删其他 Worker 持有的锁。"""
    try:
        r = stock_cache.get_redis()
        key = CLAIM_PREFIX + str(rid)
        return bool(r.eval(_RELEASE_CLAIM_LUA, 1, key, str(owner)))
    except Exception:
        return False


def _done_mark(rid, name):
    return "%s%s:%s" % (MARK_PREFIX, name, str(rid or "").strip())


def _mark(rid, name):
    """幂等标记；只用于「已经做过一次」的后台副作用，失败不影响主流程。"""
    try:
        stock_cache.get_redis().set(_done_mark(rid, name), "1", ex=max(7200, int(settings()["reserve_ttl"]) * 4))
    except Exception:
        pass


def _marked(rid, name):
    try:
        return bool(stock_cache.get_redis().exists(_done_mark(rid, name)))
    except Exception:
        return False


# --------------------------------------------------------------------------
# 队列
# --------------------------------------------------------------------------
def ensure_group():
    """创建消费组；id=0 让 Worker 连历史消息一起消费，避免重启丢单。"""
    try:
        stock_cache.get_redis().xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def enqueue(payload):
    try:
        stock_cache.get_redis().xadd(
            STREAM, {"data": json.dumps(payload, ensure_ascii=False)},
            maxlen=200000, approximate=True,
        )
        return True, ""
    except Exception as exc:
        return False, f"订单队列投递失败：{exc}"


def submit(payload):
    """提交一次结算：原子预占库存 + 写状态 + 入队。返回 (是否成功, 提示/状态, rid)。"""
    rid = str(payload.get("request_id") or "").strip()
    if not valid_request_id(rid):
        return False, "request_id 不合法", rid
    if exists(rid):
        state = get_status(rid) or {}
        return True, {"duplicate": True, **(state)}, rid

    ok, msg = stock_cache.reserve(rid, payload.get("lines") or [])
    if not ok:
        set_status(rid, "failed", error=msg)
        return False, msg, rid
    if msg == "duplicate":
        state = get_status(rid) or {"status": "queued", "request_id": rid}
        return True, {"duplicate": True, **state}, rid

    set_status(rid, "queued",
               user_id=str((payload.get("user") or {}).get("id") or ""),
               item_count=len(payload.get("lines") or []))
    ok, msg = enqueue(payload)
    if not ok:
        stock_cache.release(rid)
        set_status(rid, "failed", error=msg)
        return False, msg, rid
    return True, "queued", rid


# --------------------------------------------------------------------------
# 后台落库
# --------------------------------------------------------------------------
def _mirror_locked(rid, lines):
    """把缓存里的预占量记回 MySQL 账面（后台执行，不占请求链路）。

    用 mc:done:mirror:<rid> 做幂等标记；抢占锁保证同一时刻只有一个 Worker 在写。
    """
    if not lines or _marked(rid, "mirror"):
        return True
    from 公共 import inventory
    from 公共.db_config import get_conn

    ok, msg = inventory.ensure_tables()
    if not ok:
        print(f"[async-order] 库存表未就绪，跳过账面同步 rid={rid}: {msg}", flush=True)
        return False
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            for line in lines:
                cur.execute(
                    "UPDATE `sku_stock` SET locked=locked+%s, version=version+1 "
                    "WHERE sku_id=%s",
                    (int(line.get("qty") or 0), str(line.get("sku_id") or "")),
                )
        conn.commit()
        _mark(rid, "mirror")
        return True
    except Exception as exc:
        conn.rollback()
        print(f"[async-order] 账面库存同步失败 rid={rid}: {exc}", flush=True)
        return False
    finally:
        conn.close()


def _existing_orders(rid):
    """重投兜底：同一 request_id 已落过库就不再插入第二条订单。"""
    try:
        from 售后.order import find_orders_by_reservation
        return find_orders_by_reservation(normalization_id(rid)) or []
    except Exception:
        return []


def handle(payload, owner="local"):
    """处理一条队列消息。返回短结果字符串，便于 Worker 打日志。"""
    from 售后.order import create_checkout_orders

    rid = str((payload or {}).get("request_id") or "").strip()
    if not rid:
        return "skip:no-request-id"
    state = get_status(rid) or {}
    if state.get("status") in ("done", "failed"):
        return "skip:already-finished"
    # 状态键即使因 TTL 过期消失了，队列里的消息仍要落库，不能当丢单处理；
    # 幂等由下面的抢占锁 + 已落库订单检查共同保证。

    try:
        got = claim(rid, owner)
    except Exception as exc:
        raise RuntimeError(f"抢占订单失败 rid={rid}: {exc}") from exc
    if not got:
        return "skip:claimed"

    lines = payload.get("lines") or []
    try:
        set_status(rid, "processing")
        order_ids = _existing_orders(rid)
        if not order_ids:
            ok, msg, order_ids = create_checkout_orders(
                payload.get("items") or [],
                payload.get("user") or {},
                payload.get("address") or "",
                None,
                phone=payload.get("phone"),
                receiver_name=payload.get("receiver_name"),
                lines=lines,
                reservation_id=normalization_id(rid),
            )
            if not ok:
                stock_cache.release(rid)
                set_status(rid, "failed", error=msg)
                return "failed:" + str(msg)[:120]

        _mirror_locked(rid, lines)
        total = sum(int(x.get("qty") or 0) for x in lines)
        set_status(rid, "done", order_ids=order_ids,
                   message=f"下单成功：共 {total} 件商品，等待商家发货")
        # 行为埋点放到后台，避免再给请求链路增加一次外部写入。
        try:
            from 公共 import behavior
            for line in lines:
                behavior.record(
                    str((payload.get("user") or {}).get("id") or ""), "purchase",
                    product_id=str(line.get("product_id") or ""),
                    product_name=str(line.get("name") or ""),
                    merchant_id=str((line.get("product") or {}).get("owner_id") or ""),
                    user_name=str((payload.get("user") or {}).get("name") or ""),
                    extra={"quantity": int(line.get("qty") or 0), "request_id": rid},
                )
        except Exception as exc:
            print(f"[async-order] 行为埋点失败 rid={rid}: {exc}", flush=True)
        return "done:" + str(len(order_ids or []))
    except Exception as exc:
        # Redis 异常要向上抛，让消息留在 pending 里等下次重投；其它异常按失败处理。
        if "Redis 不可达" in str(exc):
            raise
        stock_cache.release(rid)
        set_status(rid, "failed", error=str(exc))
        return "error:" + str(exc)[:120]
    finally:
        release_claim(rid, owner)


def _reclaim(count):
    """接管超时未确认的消息（Worker 崩溃时兜底）。"""
    try:
        result = stock_cache.get_redis().xautoclaim(
            STREAM, GROUP, "reclaimer", min_idle_time=RECLAIM_IDLE_MS,
            start_id="0-0", count=count,
        )
    except Exception:
        return []
    if not isinstance(result, (list, tuple)) or len(result) < 2:
        return []
    out = []
    for msg_id, fields in result[1] or []:
        try:
            payload = json.loads((fields or {}).get("data") or "{}")
        except Exception:
            payload = {}
        out.append((msg_id, payload))
    return out


def _poll_once(consumer_name):
    batch = int(settings()["batch_size"])
    block = int(settings()["queue_poll_timeout_ms"])
    r = stock_cache.get_redis()
    reclaimed = _reclaim(min(batch, 32))
    pending = []
    if reclaimed:
        pending = reclaimed
    else:
        resp = r.xreadgroup(GROUP, consumer_name, {STREAM: ">"},
                            count=batch, block=block) or []
        for _stream, items in resp:
            for msg_id, fields in items or []:
                try:
                    payload = json.loads((fields or {}).get("data") or "{}")
                except Exception:
                    payload = {}
                pending.append((msg_id, payload))
    for msg_id, payload in pending:
        try:
            result = handle(payload, owner=consumer_name)
            print(f"[async-order] {payload.get('request_id')}: {result}", flush=True)
        except Exception as exc:
            print(f"[async-order] 处理失败，消息保留待重投：{exc}", flush=True)
            continue
        try:
            r.xack(STREAM, GROUP, msg_id)
        except Exception as exc:
            print(f"[async-order] 消息确认失败（下次会重投）：{exc}", flush=True)


def _worker_loop():
    consumer_name = "%s-%s" % (os.environ.get("KB_ASYNC_NODE") or "web", os.getpid())
    while True:
        try:
            ensure_group()
            break
        except Exception as exc:
            # Redis 可能比 Web 进程晚启动；不能因为一次失败就永久退出落库线程。
            delay = max(1, int(settings()["queue_poll_timeout_ms"]) / 1000)
            print(f"[async-order] 消费组未就绪，{delay:.1f}s 后重试：{exc}", flush=True)
            time.sleep(delay)
    while True:
        try:
            _poll_once(consumer_name)
        except Exception as exc:
            delay = max(1, int(settings()["queue_poll_timeout_ms"]) / 1000)
            print(f"[async-order] 队列读取失败，{delay:.1f}s 后重试：{exc}", flush=True)
            try:
                ensure_group()  # Redis 重启后消费组可能没了
            except Exception:
                pass
            time.sleep(delay)


def start_worker():
    """启动 Web 进程内的后台落库线程，重复调用只启动一次。"""
    global _WORKER
    if not settings()["enabled"] or not settings()["in_process_worker"]:
        return None
    with _WORKER_LOCK:
        if _WORKER is not None:
            return _WORKER
        t = threading.Thread(target=_worker_loop, name="async-order-worker", daemon=True)
        t.start()
        _WORKER = t
        return t


# --------------------------------------------------------------------------
# 支付 / 取消后的缓存与账面结算
# --------------------------------------------------------------------------
def _reservation_items(rid):
    """从预占记录里取 {sku_id: qty}；预占已过期时返回空。"""
    raw = stock_cache.reservation(rid) or {}
    out = {}
    for sku, qty in raw.items():
        if sku == "__expires":
            continue
        try:
            out[str(sku)] = max(0, int(qty))
        except (TypeError, ValueError):
            continue
    return out


def confirm_reservation(rid):
    """支付成功：缓存 locked->sold，MySQL 账面同步扣减。返回 (是否成功, 提示)。"""
    rid = str(rid or "").strip()
    if not rid:
        return False, "缺少预占号"
    if _marked(rid, "confirm"):
        return True, "已确认"
    items = _reservation_items(rid)
    if not items:
        return False, "预占已失效或已结算"
    from 公共.db_config import get_conn
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            for sku, qty in items.items():
                cur.execute(
                    "UPDATE `sku_stock` SET stock=GREATEST(stock-%s, 0), "
                    "locked=GREATEST(locked-%s, 0), sold=sold+%s, version=version+1 "
                    "WHERE sku_id=%s",
                    (qty, qty, qty, sku),
                )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        return False, f"账面库存确认失败：{exc}"
    finally:
        conn.close()
    stock_cache.confirm(rid)
    _mark(rid, "confirm")
    return True, "库存已扣减"


def _decrement_locked(rid, items):
    """把账面 locked 减回去；用标记保证取消与超时清理不会重复扣。"""
    if not items or _marked(rid, "release"):
        return True, ""
    from 公共.db_config import get_conn
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            for sku, qty in items.items():
                cur.execute(
                    "UPDATE `sku_stock` SET locked=GREATEST(locked-%s, 0), "
                    "version=version+1 WHERE sku_id=%s",
                    (qty, sku),
                )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        return False, f"账面库存释放失败：{exc}"
    finally:
        conn.close()
    _mark(rid, "release")
    return True, ""


def release_reservation(rid, reason="cancelled"):
    """未支付取消 / 下单失败：缓存与账面都把 locked 放回 available。"""
    rid = str(rid or "").strip()
    if not rid:
        return False, "缺少预占号"
    if _marked(rid, "release"):
        return True, "已释放"
    items = _reservation_items(rid)
    if not items:
        return True, "预占已释放或已过期"
    ok, msg = _decrement_locked(rid, items)
    if not ok:
        return False, msg
    stock_cache.release(rid)
    return True, "预占已释放"


def sync_expired_releases(released):
    """缓存清理线程已释放的预占，补做账面 locked 回退。

    released: {rid: {sku_id: qty}}，明细由 stock_cache.release_expired 在删除前快照。
    """
    for rid, items in (released or {}).items():
        try:
            clean = {}
            for sku, qty in (items or {}).items():
                try:
                    clean[str(sku)] = max(0, int(qty))
                except (TypeError, ValueError):
                    continue
            ok, msg = _decrement_locked(str(rid), clean)
            if not ok:
                print(f"[async-order] 过期预占账面同步失败 rid={rid}: {msg}", flush=True)
        except Exception as exc:
            print(f"[async-order] 过期预占账面同步异常 rid={rid}: {exc}", flush=True)


def restock_async(sku_id, qty):
    """已支付订单取消：缓存与账面同时回补。"""
    from 公共 import inventory
    ok, msg = inventory.restock(sku_id, qty)
    if ok:
        stock_cache.restock(sku_id, qty)
    return ok, msg
