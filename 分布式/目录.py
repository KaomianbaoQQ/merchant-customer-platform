"""商品目录缓存与下单项规范化。

原始 公共/store.py 每次读商品 JSON 都要抢 fcntl 文件锁，高频下单时会被序列化。
POC 把商品目录缓存在 Redis（默认 30 秒），下单接口只读缓存， Worker 侧仍使用
权威商品数据落库。
"""
import json

from .配置 import settings
from .库存 import get_redis

_CATALOG_KEY = "poc:catalog"
_LOCAL_CACHE = None
_LOCAL_CACHE_AT = 0.0


def get_products(force=False):
    """返回商品列表（含被下架商品，由调用方自行过滤）。"""
    import time
    global _LOCAL_CACHE, _LOCAL_CACHE_AT
    ttl = int(settings()["catalog_ttl"])
    now = time.time()

    if not force and _LOCAL_CACHE is not None and now - _LOCAL_CACHE_AT < ttl:
        return _LOCAL_CACHE

    try:
        r = get_redis()
        raw = None if force else r.get(_CATALOG_KEY)
        if raw:
            products = json.loads(raw)
        else:
            from 公共 import store
            products = store.list_products(include_offline=True)
            r.setex(_CATALOG_KEY, max(1, ttl),
                    json.dumps(products, ensure_ascii=False))
    except Exception:
        # Redis 不可用时降级为直读文件，保证接口仍可用
        from 公共 import store
        products = store.list_products(include_offline=True)

    _LOCAL_CACHE = products
    _LOCAL_CACHE_AT = now
    return products


def normalize(items):
    """校验并合并下单项，返回 (是否成功, 提示, lines)。

    lines 结构与 公共.inventory.normalize_order_items() 一致，可直接传给
    售后.order.create_checkout_orders() 的 lines 参数。
    """
    from collections import OrderedDict
    from 公共 import inventory

    products = {str(p.get("id")): p for p in get_products() if p.get("id")}
    merged = OrderedDict()
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        pid = str(raw.get("product_id") or "").strip()
        product = products.get(pid)
        if not pid or product is None:
            name = str(raw.get("name") or "该商品").strip()
            return False, f"下单失败：「{name}」已下架或不存在", []

        defs = inventory.sku_definitions(product)
        sid = str(raw.get("sku_id") or "").strip()
        sku = next((s for s in defs if s["sku_id"] == sid), None) if sid else defs[0]
        if sku is None:
            return False, f"下单失败：「{product.get('name')}」所选规格已失效", []

        try:
            qty = int(raw.get("qty") or 1)
        except (TypeError, ValueError):
            qty = 1
        qty = min(max(qty, 1), 999)

        key = (pid, sku["sku_id"])
        if key in merged:
            merged[key]["qty"] = min(merged[key]["qty"] + qty, 999)
        else:
            merged[key] = {
                "product_id": pid,
                "sku_id": sku["sku_id"],
                "sku_name": sku["name"],
                "name": str(product.get("name") or ""),
                "price": float(sku.get("price") or 0),
                "qty": qty,
                "product": product,
            }

    lines = list(merged.values())
    if not lines:
        return False, "下单失败：购物袋为空", []
    return True, "", lines


def offline_ids():
    """平台下架商品 ID 集合。"""
    try:
        from 公共.platform_state import offline_product_ids
        return set(offline_product_ids() or [])
    except Exception:
        return set()


def refresh():
    """强制刷新商品目录缓存。"""
    return get_products(force=True)
