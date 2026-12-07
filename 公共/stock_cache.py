"""独立库存缓存：SKU 可售量的实时来源。

分工：
    MySQL cs.sku_stock  —— 账面库存（Worker 后台落库时更新）
    Redis mc:stock:*     —— 实时库存（请求链路唯一读写来源）

一次结算的多个 SKU 在一段 Lua 脚本里完成「检查 + 扣减」，不做逐行数据库事务，
因此下单接口不再被 MySQL 行锁 / 连接池拖住。预占记录 mc:resv:<rid> 带到期时间，
由后台线程定时把超时未落库的库存放回。

与 分布式/库存.py（POC 压测专用、库存只有可售数一个整数）互不干扰：本模块用
mc: 前缀并保留 stock/locked/sold 四个字段，能支撑支付确认、取消释放、售后回补。
"""
import json
import threading
import time

from .async_config import settings

STOCK_PREFIX = "mc:stock:"
RESV_PREFIX = "mc:resv:"
RESV_EXP_KEY = "mc:resv:exp"
PROD_SKUS_PREFIX = "mc:prod_skus:"
SEEDED_KEY = "mc:seeded"

# 检查全部 SKU 后才扣减，避免「部分预占」；同 request_id 并发重入直接返回 {2, ...} 防止重复扣减。
# KEYS[1]=stockPrefix, KEYS[2]=rkey, KEYS[3]=expKey(ZSET)
# ARGV[1]=now(秒时间戳), ARGV[2]=ttl(秒), ARGV[3]=rid, ARGV[4]=sku数量, ARGV[5..]=sku,qty交替
# 返回: {1, '', 0, 0}=预占成功 | {2, '', 0, 0}=重复预占 | {0, 失败SKU, 剩余可售, 需要数量}=库存不足
_RESERVE_LUA = """
local stockPrefix = KEYS[1]
local rkey = KEYS[2]
local expKey = KEYS[3]
if redis.call('EXISTS', rkey) == 1 then
  return {2, '', 0, 0}
end
local now = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local rid = ARGV[3]
local count = tonumber(ARGV[4])
local idx = 5
for i=1,count do
  local sku = ARGV[idx]
  local qty = tonumber(ARGV[idx + 1])
  idx = idx + 2
  local key = stockPrefix .. sku
  if redis.call('EXISTS', key) == 0 then
    return {0, sku, -1, qty}
  end
  local avail = tonumber(redis.call('HGET', key, 'available') or '0')
  if avail < qty then
    return {0, sku, avail, qty}
  end
end
idx = 5
for i=1,count do
  local sku = ARGV[idx]
  local qty = tonumber(ARGV[idx + 1])
  idx = idx + 2
  local key = stockPrefix .. sku
  redis.call('HINCRBY', key, 'available', -qty)
  redis.call('HINCRBY', key, 'locked', qty)
  redis.call('HSET', rkey, sku, qty)
end
local expires = now + ttl
redis.call('HSET', rkey, '__expires', tostring(expires))
redis.call('ZADD', expKey, expires, rid)
return {1, '', 0, 0}
"""

# 释放 / 确认：释放把 locked 还回 available；确认把 locked 转为 sold；同步从过期 ZSET 移除
_FINISH_LUA = """
local stockPrefix = KEYS[1]
local rkey = KEYS[2]
local expKey = KEYS[3]
local mode = ARGV[1]
local rid = ARGV[2]
redis.call('ZREM', expKey, rid)
if redis.call('EXISTS', rkey) == 0 then
  return 0
end
local items = redis.call('HGETALL', rkey)
for i=1,#items,2 do
  local sku = items[i]
  if sku ~= '__expires' then
    local qty = tonumber(items[i + 1])
    local key = stockPrefix .. sku
    if mode == 'confirm' then
      redis.call('HINCRBY', key, 'stock', -qty)
      redis.call('HINCRBY', key, 'sold', qty)
    else
      redis.call('HINCRBY', key, 'available', qty)
    end
    redis.call('HINCRBY', key, 'locked', -qty)
  end
end
redis.call('DEL', rkey)
return #items / 2
"""

_CLIENT = None
_CLIENT_LOCK = threading.Lock()
_CLEANUP_STARTED = False


def get_redis():
    """进程内复用一个 Redis 客户端；未配置缓存地址时视为不可用。"""
    global _CLIENT
    if _CLIENT is None:
        with _CLIENT_LOCK:
            if _CLIENT is None:
                url = str(settings()["redis_url"] or "").strip()
                if not url:
                    raise RuntimeError("未配置 async_orders.redis_url")
                import redis
                _CLIENT = redis.Redis.from_url(
                    url, decode_responses=True,
                    socket_connect_timeout=2, socket_timeout=2,
                    health_check_interval=30,
                )
    return _CLIENT


def available():
    """缓存是否启用且可达。"""
    if not settings()["enabled"]:
        return False
    try:
        get_redis().ping()
        return True
    except Exception:
        return False


def _pairs(lines):
    """按 sku_id 聚合数量，防止同一 SKU 在明细中重复出现时绕过库存校验。"""
    totals = {}
    for line in lines or []:
        sid = str(line.get("sku_id") or "").strip()
        try:
            qty = int(line.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0
        if sid and qty > 0:
            totals[sid] = totals.get(sid, 0) + qty
    out = []
    for sid, qty in totals.items():
        out.extend([sid, str(qty)])
    return out


def reserve(request_id, lines, ttl_seconds=None):
    """原子预占一次结算的全部 SKU。返回 (是否成功, 提示)。

    若同 request_id 并发重入且预占键已存在，返回 (True, "duplicate")。
    """
    rid = str(request_id or "").strip()
    pairs = _pairs(lines)
    if not rid:
        return False, "缺少请求号"
    if not pairs:
        return False, "没有可预占的商品"
    now = int(time.time())
    ttl = int(ttl_seconds or settings()["reserve_ttl"])
    try:
        result = get_redis().eval(
            _RESERVE_LUA, 3, STOCK_PREFIX, RESV_PREFIX + rid, RESV_EXP_KEY,
            str(now), str(ttl), rid, str(len(pairs) // 2), *pairs,
        )
    except Exception as exc:
        return False, f"库存缓存不可用：{exc}"
    code = int(result[0])
    if code == 2:
        return True, "duplicate"
    if code != 1:
        return False, "SKU %s 库存不足：需要 %s 件，当前可售 %s 件" % (
            result[1], result[3], result[2])
    return True, "库存已预占"


def commit(request_id):
    """落库成功：删除预占记录（库存已在 reserve 时扣减，locked 等待支付确认）。"""
    rid = str(request_id or "").strip()
    if not rid:
        return 0
    try:
        pipe = get_redis().pipeline(transaction=False)
        pipe.delete(RESV_PREFIX + rid)
        pipe.zrem(RESV_EXP_KEY, rid)
        res = pipe.execute()
        return int(res[0] or 0)
    except Exception:
        return 0


def release(request_id):
    """落库失败 / 超时：把预占的库存放回可售。"""
    return _finish(request_id, "release")


def confirm(request_id):
    """支付成功：locked 转为 sold（缓存与 MySQL 账面同步执行）。"""
    return _finish(request_id, "confirm")


def _finish(request_id, mode):
    rid = str(request_id or "").strip()
    if not rid:
        return 0
    try:
        return int(get_redis().eval(
            _FINISH_LUA, 3, STOCK_PREFIX, RESV_PREFIX + rid, RESV_EXP_KEY,
            mode, rid,
        ) or 0)
    except Exception:
        return 0


def reservation(request_id):
    """查看预占明细（调试 / 排查用）。"""
    rid = str(request_id or "").strip()
    if not rid:
        return {}
    try:
        return get_redis().hgetall(RESV_PREFIX + rid)
    except Exception:
        return {}


def restock(sku_id, qty):
    """售后回补：已售出的数量退回可售库存。"""
    sid = str(sku_id or "").strip()
    try:
        qty = int(qty)
    except (TypeError, ValueError):
        qty = 0
    if not sid or qty <= 0:
        return False
    try:
        r = get_redis()
        key = STOCK_PREFIX + sid
        if not r.exists(key):
            return False
        r.hincrby(key, "stock", qty)
        r.hincrby(key, "available", qty)
        sold = int(r.hget(key, "sold") or 0)
        if sold > 0:
            r.hset(key, "sold", max(0, sold - qty))
        return True
    except Exception:
        return False


def refresh_sku(sku_id):
    """用 MySQL 账面值刷新单个 SKU 的缓存（商户改库存后调用）。"""
    sid = str(sku_id or "").strip()
    if not sid:
        return False
    from 公共.db_config import get_conn
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT sku_id, product_id, sku_name, price, stock, locked, sold "
                "FROM `sku_stock` WHERE sku_id=%s", (sid,),
            )
            row = cur.fetchone()
    except Exception:
        return False
    finally:
        conn.close()
    if not row:
        return False
    return _write_sku(sid, row)


def _sku_payload(sid, row):
    stock = int(row.get("stock") or 0)
    locked = int(row.get("locked") or 0)
    pid = str(row.get("product_id") or "")
    return pid, {
        "sku_id": sid,
        "product_id": pid,
        "sku_name": str(row.get("sku_name") or ""),
        "price": str(row.get("price") or 0),
        "stock": stock,
        "locked": locked,
        "sold": int(row.get("sold") or 0),
        "available": max(0, stock - locked),
    }


def _write_sku(sid, row):
    pid, data = _sku_payload(sid, row)
    try:
        pipe = get_redis().pipeline(transaction=False)
        pipe.hset(STOCK_PREFIX + sid, mapping=data)
        if pid:
            pipe.sadd(PROD_SKUS_PREFIX + pid, sid)
        pipe.execute()
        return True
    except Exception:
        return False


def seed_from_mysql(force=False):
    """把 cs.sku_stock 的可售量灌入缓存（使用 pipeline 批量写入并建立商品->SKU 索引）。"""
    try:
        from 公共 import inventory
        rows = inventory.stock_rows()
    except Exception as exc:
        return False, f"读取 MySQL 库存失败：{exc}", 0
    count = 0
    try:
        r = get_redis()
        pipe = r.pipeline(transaction=False)
        pending = 0
        for _pid, skus in rows.items():
            for sid, row in skus.items():
                sid_s = str(sid)
                pid, data = _sku_payload(sid_s, row)
                pipe.hset(STOCK_PREFIX + sid_s, mapping=data)
                if pid:
                    pipe.sadd(PROD_SKUS_PREFIX + pid, sid_s)
                count += 1
                pending += 1
                if pending >= 500:
                    pipe.execute()
                    pending = 0
        if pending:
            pipe.execute()
        if count:
            r.set(SEEDED_KEY, str(int(time.time())))
    except Exception as exc:
        return False, f"同步库存到缓存失败：{exc}", count
    return True, f"已同步 {count} 个 SKU 到独立库存缓存", count


def ensure_seeded():
    """缓存为空时懒加载一次账面库存，避免刚启动商品没有可售量。"""
    try:
        r = get_redis()
        if r.exists(SEEDED_KEY):
            return
        seed_from_mysql(force=True)
    except Exception:
        pass


def _batch_hgetall(r, keys, chunk_size=500):
    """按批通过 pipeline 读取多个 Hash，消除 N+1 往返开销。"""
    results = []
    for i in range(0, len(keys), chunk_size):
        chunk = keys[i:i + chunk_size]
        pipe = r.pipeline(transaction=False)
        for k in chunk:
            pipe.hgetall(k)
        results.extend(zip(chunk, pipe.execute()))
    return results


def snapshot(product_ids=None):
    """批量读库存快照，结构与 公共.inventory.stock_rows() 一致。

    传入 product_ids 时优先通过 mc:prod_skus:<pid> 索引精准批量读取；
    全量读取或索引缺失时使用 scan + pipeline 批量拉取；缓存不可用时降级读数据库。
    """
    try:
        ensure_seeded()
        r = get_redis()
        wanted = [str(x) for x in product_ids if str(x)] if product_ids else None
        keys = []
        if wanted:
            pipe = r.pipeline(transaction=False)
            for pid in wanted:
                pipe.smembers(PROD_SKUS_PREFIX + pid)
            sku_sets = pipe.execute()
            for sids in sku_sets:
                for sid in sids or ():
                    keys.append(STOCK_PREFIX + str(sid))
        wanted_set = set(wanted) if wanted else None
        if not keys:
            # 全量查询，或老缓存尚未建立 mc:prod_skus:* 索引时的兼容回退
            keys = list(r.scan_iter(match=STOCK_PREFIX + "*", count=500))

        out = {}
        for key, row in _batch_hgetall(r, keys):
            if not row:
                continue
            pid = str(row.get("product_id") or "")
            if wanted_set is not None and pid not in wanted_set:
                continue
            sid = str(row.get("sku_id") or key[len(STOCK_PREFIX):])
            out.setdefault(pid, {})[sid] = {
                "sku_id": sid,
                "product_id": pid,
                "sku_name": row.get("sku_name") or "",
                "price": row.get("price") or 0,
                "stock": int(row.get("stock") or 0),
                "locked": int(row.get("locked") or 0),
                "sold": int(row.get("sold") or 0),
                # 实时可售来自缓存的扣减结果，不能用 stock-locked 重算：
                # 账面 stock 只在支付确认 / 回补时才变。
                "available": int(row.get("available") or 0),
            }
        return out
    except Exception:
        from 公共 import inventory
        return inventory.stock_rows(product_ids)


def release_expired():
    """把超时未落库的预占放回可售（按 ZSET 过期索引精准拉取）。返回释放的预占数。"""
    try:
        r = get_redis()
    except Exception:
        return 0
    count = 0
    released = {}
    now = int(time.time())
    while True:
        try:
            expired_rids = r.zrangebyscore(RESV_EXP_KEY, "-inf", now, start=0, num=200)
        except Exception:
            break
        if not expired_rids:
            break
        keys = [RESV_PREFIX + str(rid) for rid in expired_rids]
        rows = _batch_hgetall(r, keys, chunk_size=200)
        for rid, (_k, row) in zip(expired_rids, rows):
            rid_s = str(rid)
            try:
                if not row:
                    # 预占 Hash 已被确认或释放，清理残留 ZSET 成员
                    r.zrem(RESV_EXP_KEY, rid_s)
                    continue
                expires = int(row.pop("__expires", 0) or 0)
                if expires > now:
                    continue
                # 并发清理由 Lua 的 EXISTS 判断兜底，同时原子从 ZSET 移除
                if _finish(rid_s, "release"):
                    count += 1
                    released[rid_s] = row
            except Exception:
                continue
        if len(expired_rids) < 200:
            break
    # 缓存里的 locked 放回去了，MySQL 账面也要同步，否则预占会被永久锁住。
    if released:
        try:
            from . import async_orders
            async_orders.sync_expired_releases(released)
        except Exception as exc:
            print(f"[stock-cache] 过期预占账面同步失败：{exc}", flush=True)
    return count


def start_cleanup_worker():
    """启动过期预占清理线程，重复调用只启动一次。"""
    global _CLEANUP_STARTED
    if _CLEANUP_STARTED or not settings()["enabled"]:
        return None
    interval = max(1, int(settings()["cleanup_interval"]))

    def loop():
        while True:
            time.sleep(interval)
            try:
                release_expired()
            except Exception:
                pass

    t = threading.Thread(target=loop, name="stock-cache-cleanup", daemon=True)
    t.start()
    _CLEANUP_STARTED = True
    return t
