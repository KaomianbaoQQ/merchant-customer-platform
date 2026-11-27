"""Redis 原子库存：预占 / 释放 / 提交。

POC 中库存以 Redis 为准，MySQL 的 cs.sku_stock 只作为初始种子来源。
一次结算的多个 SKU 在一段 Lua 脚本里完成检查与扣减，避免超卖，也不需要
跨进程文件锁或逐单 MySQL 行锁。
"""
import json

from .配置 import settings

PREFIX = "poc"

_RESERVE_LUA = """
local prefix = KEYS[1]
local req = ARGV[1]
local ttl = tonumber(ARGV[2])
local count = tonumber(ARGV[3])
local idx = 4
for i=1,count do
  local sku = ARGV[idx]
  local qty = tonumber(ARGV[idx + 1])
  idx = idx + 2
  local cur = tonumber(redis.call('GET', prefix .. ':stock:' .. sku) or '0')
  if cur < qty then
    return {0, sku, cur, qty}
  end
end
idx = 4
for i=1,count do
  local sku = ARGV[idx]
  local qty = tonumber(ARGV[idx + 1])
  idx = idx + 2
  redis.call('DECRBY', prefix .. ':stock:' .. sku, qty)
end
local rkey = prefix .. ':resv:' .. req
redis.call('DEL', rkey)
idx = 4
for i=1,count do
  local sku = ARGV[idx]
  local qty = tonumber(ARGV[idx + 1])
  idx = idx + 2
  redis.call('HSET', rkey, sku, qty)
end
redis.call('EXPIRE', rkey, ttl)
return {1, '', 0, 0}
"""

_RELEASE_LUA = """
local rkey = KEYS[1] .. ':resv:' .. ARGV[1]
if redis.call('EXISTS', rkey) == 0 then
  return 0
end
local items = redis.call('HGETALL', rkey)
for i=1,#items,2 do
  redis.call('INCRBY', KEYS[1] .. ':stock:' .. items[i], tonumber(items[i + 1]))
end
redis.call('DEL', rkey)
return #items / 2
"""

_CLIENT = None


def get_redis():
    """进程内复用一个 Redis 客户端。"""
    global _CLIENT
    if _CLIENT is None:
        import redis
        _CLIENT = redis.Redis.from_url(
            settings()["redis_url"],
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
            health_check_interval=30,
        )
    return _CLIENT


def _stock_key(sku_id):
    return f"{PREFIX}:stock:{sku_id}"


def seed(sku_id, available, force=False):
    """初始化 Redis 库存。默认不覆盖已有计数，压测前可用 force=True 重置。"""
    sku_id = str(sku_id or "").strip()
    if not sku_id:
        return False, "缺少 SKU ID"
    try:
        available = max(0, int(available))
    except (TypeError, ValueError):
        return False, "库存必须是非负整数"
    r = get_redis()
    key = _stock_key(sku_id)
    if force:
        r.set(key, available)
    else:
        r.setnx(key, available)
    return True, f"SKU {sku_id} 可售库存已设为 {available}"


def seed_from_mysql(force=False):
    """从 cs.sku_stock 同步可售库存到 Redis（stock - locked）。"""
    try:
        from 公共 import inventory
        rows = inventory.stock_rows()
    except Exception as exc:
        return False, f"读取 MySQL 库存失败：{exc}", 0

    count = 0
    for _pid, skus in rows.items():
        for sid, row in skus.items():
            available = max(0, int(row.get("stock") or 0) - int(row.get("locked") or 0))
            ok, _ = seed(sid, available, force=force)
            count += 1 if ok else 0
    return True, f"已从 MySQL 同步 {count} 个 SKU 到 Redis", count


def stock_of(sku_id):
    """查询某个 SKU 的可售数量。"""
    try:
        return int(get_redis().get(_stock_key(sku_id)) or 0)
    except Exception:
        return 0


def reserve(request_id, lines):
    """原子预占一次结算的全部 SKU。

    lines 为 公共.inventory.normalize_order_items() 同结构列表，每项需含
    sku_id / qty。返回 (是否成功, 提示)。
    """
    request_id = str(request_id or "").strip()
    pairs = []
    for line in lines or []:
        sid = str(line.get("sku_id") or "").strip()
        try:
            qty = int(line.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0
        if not sid or qty <= 0:
            continue
        pairs.extend([sid, str(qty)])
    if not pairs:
        return False, "没有可预占的商品"

    ttl = int(settings()["reservation_ttl"])
    args = [request_id, str(ttl), str(len(pairs) // 2)] + pairs
    result = get_redis().eval(_RESERVE_LUA, 1, PREFIX, *args)
    if int(result[0]) != 1:
        sku = result[1]
        available = result[2]
        need = result[3]
        return False, f"SKU {sku} 库存不足：需要 {need} 件，当前可售 {available} 件"
    return True, "Redis 库存预占成功"


def commit(request_id):
    """订单落库成功后删除预占记录（库存已在 reserve 时扣减）。"""
    request_id = str(request_id or "").strip()
    if not request_id:
        return 0
    return int(get_redis().delete(f"{PREFIX}:resv:{request_id}") or 0)


def release(request_id):
    """订单落库失败时回滚预占，把库存加回去。"""
    request_id = str(request_id or "").strip()
    if not request_id:
        return 0
    try:
        return int(get_redis().eval(_RELEASE_LUA, 1, PREFIX, request_id) or 0)
    except Exception:
        return 0


def reservation(request_id):
    """查看某个请求的预占明细。"""
    request_id = str(request_id or "").strip()
    if not request_id:
        return {}
    try:
        return get_redis().hgetall(f"{PREFIX}:resv:{request_id}")
    except Exception:
        return {}


def dump_stock():
    """导出全部库存计数（调试用）。"""
    try:
        keys = get_redis().keys(f"{PREFIX}:stock:*")
        return {k.split(":", 2)[-1]: int(get_redis().get(k) or 0) for k in keys}
    except Exception:
        return {}
