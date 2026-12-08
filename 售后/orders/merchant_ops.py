"""商户订单统计、查询、发货与订单状态流转（确认收货 / 取消）。"""
from datetime import datetime
from decimal import Decimal

from 公共.db_config import get_conn, get_read_conn
from 物流.repository import ensure_logistics, create_logistics, waybill_exists
from 物流.status import format_datetime
from .schema import TABLE, ORDER_STATUS_TEXTS, ensure_tables, _write_log
from .helpers import (
    _s, effective_quantity, base_goodsname, normalize_waybill, order_status,
)

_STATS_AGG_SQL = (
    "SUM(COALESCE(NULLIF(`quantity`, 0), 1)) AS sales, "
    "SUM(`price` * COALESCE(NULLIF(`quantity`, 0), 1)) AS amount, "
    "COUNT(*) AS order_count, "
    "COUNT(DISTINCT NULLIF(`user_id`, '')) AS buyer_count"
)

def product_order_stats(products, include_orders=True):
    """按商品汇总订单，供商户后台展示「浏览量 / 销量 / 销售额 / 买家」。

    参数 products: 商品 dict 列表（需含 id / name）。
        include_orders=False 时只返回汇总（列表页用），把 SUM/COUNT 交给 MySQL，
        不再把 9 万条订单搬进 Python（8 并发下这是列表接口卡 15 秒的主因）。
        include_orders=True 时额外返回订单明细（单个商品详情页用），只查该商品的订单。
    返回 {product_id: {
        "sales": 销量件数, "sales_amount": 销售额, "order_count": 订单数,
        "buyer_count": 买家数, "orders": [订单明细...]
    }}
    订单通过 product_id 归属；老订单没有 product_id 时按商品名兜底匹配。
    """
    ensure_logistics()
    id_set = {str(p.get("id")) for p in products if p.get("id")}
    name_to_id = {}
    for p in products:
        if p.get("id"):
            name_to_id[base_goodsname(p.get("name"))] = str(p.get("id"))

    stats = {
        pid: {"sales": 0, "sales_amount": 0.0, "order_count": 0,
              "buyer_count": 0, "orders": []}
        for pid in id_set
    }
    if not stats:
        return stats

    if not include_orders:
        rows = []
        legacy = []
        conn = get_read_conn()
        try:
            with conn.cursor() as cur:
                marks = ",".join(["%s"] * len(id_set))
                cur.execute(
                    f"SELECT `product_id`, {_STATS_AGG_SQL} FROM {TABLE} "
                    f"WHERE `product_id` IN ({marks}) GROUP BY `product_id`",
                    list(id_set),
                )
                rows = cur.fetchall() or []
                if name_to_id:
                    cur.execute(
                        f"SELECT `goodsname`, {_STATS_AGG_SQL} FROM {TABLE} "
                        "WHERE `product_id` IS NULL OR `product_id`='' GROUP BY `goodsname`"
                    )
                    legacy = cur.fetchall() or []
        finally:
            conn.close()
        for r in rows:
            item = stats.get(str(r["product_id"]))
            if item is not None:
                _merge_stat(item, r)
        for r in legacy:
            pid = name_to_id.get(base_goodsname(r.get("goodsname")))
            if pid in stats:
                _merge_stat(stats[pid], r)
        return stats

    select_cols = (
        "o.id, o.goodsname, o.product_id, o.quantity, o.price, o.name, o.user_id, "
        "o.address, o.waybill, o.create_time, "
        "l.shipped_at, l.estimated_arrival, l.carrier"
    )
    conn = get_read_conn()
    try:
        with conn.cursor() as cur:
            rows = []
            marks = ",".join(["%s"] * len(id_set))
            cur.execute(
                f"SELECT {select_cols} FROM {TABLE} o "
                "LEFT JOIN `logistics` l ON o.waybill = l.waybill "
                f"WHERE o.product_id IN ({marks}) ORDER BY o.create_time DESC",
                list(id_set),
            )
            rows.extend(cur.fetchall())
            if name_to_id:
                cur.execute(
                    f"SELECT {select_cols} FROM {TABLE} o "
                    "LEFT JOIN `logistics` l ON o.waybill = l.waybill "
                    "WHERE o.product_id IS NULL OR o.product_id='' "
                    "ORDER BY o.create_time DESC"
                )
                rows.extend(cur.fetchall())
    finally:
        conn.close()

    buyers = {pid: set() for pid in stats}
    for r in rows:
        pid = str(r.get("product_id") or "")
        if pid not in stats:
            pid = name_to_id.get(base_goodsname(r.get("goodsname")))
        if pid not in stats:
            continue
        qty = effective_quantity(r)
        try:
            price = float(r.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        step, text = order_status(r)
        entry = {
            "order_id": r.get("id"),
            "goodsname": r.get("goodsname"),
            "quantity": qty,
            "price": price,
            "amount": round(price * qty, 2),
            "user_id": str(r.get("user_id") or ""),
            "user_name": r.get("name") or "",
            "address": r.get("address") or "",
            "waybill": r.get("waybill") or "",
            "status_step": step,
            "status_text": text,
            "create_time": str(r.get("create_time") or ""),
        }
        item = stats[pid]
        item["sales"] += qty
        item["sales_amount"] += entry["amount"]
        item["order_count"] += 1
        if entry["user_id"]:
            buyers[pid].add(entry["user_id"])
        item["orders"].append(entry)

    for pid, item in stats.items():
        item["buyer_count"] = len(buyers[pid])
        item["sales_amount"] = round(item["sales_amount"], 2)
    return stats

def _merge_stat(item, row):
    """把聚合查询的一行合并进单个商品的汇总。"""
    item["sales"] += int(row.get("sales") or 0)
    item["sales_amount"] = round(item["sales_amount"] + float(row.get("amount") or 0), 2)
    item["order_count"] += int(row.get("order_count") or 0)
    item["buyer_count"] += int(row.get("buyer_count") or 0)

def _order_owned_by(order, product_ids, product_names, strict=False, merchant_id=None):
    """订单是否属于该商户。

    优先级：
        1) 订单记录了 merchant_id（新订单）→ 必须与当前商家一致（最精确）；
        2) 老订单没有 merchant_id → 按 product_id 匹配；
        3) 再老的订单没有 product_id → 按商品名兜底。
    strict=True（发货鉴权）时：订单已有 product_id 就必须匹配该商户商品，
    避免不同商户商品重名时误操作别人的订单。
    """
    mid = str(order.get("merchant_id") or "")
    if mid and merchant_id:
        return mid == str(merchant_id)
    pid = str(order.get("product_id") or "")
    if pid:
        if pid in product_ids:
            return True
        return (not strict) and (base_goodsname(order.get("goodsname")) in product_names)
    return base_goodsname(order.get("goodsname")) in product_names

def _order_entry(r):
    """把一行订单 + 物流整理成商家 / 聊天界面可用的字典。"""
    qty = effective_quantity(r)
    try:
        price = float(r.get("price") or 0)
    except (TypeError, ValueError):
        price = 0.0
    step, text = order_status(r)
    return {
        "order_id": r.get("id"),
        "goodsname": r.get("goodsname"),
        "product_id": r.get("product_id") or "",
        "quantity": qty,
        "price": price,
        "amount": round(price * qty, 2),
        "user_id": str(r.get("user_id") or ""),
        "user_name": r.get("name") or "",
        "phone": r.get("phone") or "",
        "address": r.get("address") or "",
        "waybill": r.get("waybill") or "",
        "group_id": r.get("group_id") or "",
        "merchant_id": str(r.get("merchant_id") or ""),
        "merchant_name": r.get("merchant_name") or "",
        "status_step": step,
        "status_text": text,
        "create_time": str(r.get("create_time") or ""),
    }

def _query_orders(user_id=None, limit=1000, where_extra="", params_extra=None):
    """查询订单（LEFT JOIN 物流）。where_extra 为额外 SQL 条件（以 AND 开头）。"""
    ensure_logistics()
    sql = (
        "SELECT o.id, o.goodsname, o.product_id, o.quantity, o.price, o.name, o.user_id, "
        "o.address, o.phone, o.waybill, o.group_id, o.merchant_id, o.merchant_name, o.create_time, "
        "l.shipped_at, l.estimated_arrival, l.carrier "
        f"FROM {TABLE} o LEFT JOIN `logistics` l ON o.waybill = l.waybill "
    )
    cond, params = [], []
    if user_id not in (None, ""):
        cond.append("o.user_id=%s")
        params.append(str(user_id))
    if where_extra:
        cond.append("(" + where_extra.strip() + ")")
        # 参数必须跟着条件一起按同样顺序追加，否则占位符与实参错位、条件全部匹配不上
        params.extend(params_extra or [])
    if cond:
        sql += "WHERE " + " AND ".join(cond) + " "
    sql += "ORDER BY o.create_time DESC"
    if limit:
        sql += " LIMIT %s"
        params.append(int(limit))

    conn = get_read_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    finally:
        conn.close()

def list_orders_for_owner(product_ids, product_names, user_id=None, status=None,
                          limit=1000, merchant_id=None):
    """商户订单列表：只包含该商户商品的订单，可按顾客 / 发货状态过滤。

    新订单按 merchant_id 精确过滤；老订单（merchant_id 为空）按 product_id /
    商品名兜底。status: None=全部 / "pending"=待发货 / "shipped"=已发货。
    """
    ids = {str(x) for x in (product_ids or []) if str(x)}
    names = {base_goodsname(n) for n in (product_names or []) if n}
    mid = str(merchant_id or "")

    where_extra = ""
    params_extra = []
    if mid:
        # 新订单：按 merchant_id 精确匹配；
        legacy_match = []
        legacy_params = []
        if ids:
            legacy_match.append("o.product_id IN (%s)" % ",".join(["%s"] * len(ids)))
            legacy_params.extend(ids)
        if names:
            legacy_match.append("o.goodsname IN (%s)" % ",".join(["%s"] * len(names)))
            legacy_params.extend(names)
        if legacy_match:
            where_extra = ("(o.merchant_id=%s OR (o.merchant_id IS NULL AND ("
                           + " OR ".join(legacy_match) + ")))")
            params_extra = [mid] + legacy_params
        else:
            where_extra = "o.merchant_id=%s"
            params_extra = [mid]

    rows = _query_orders(user_id=user_id, limit=limit,
                         where_extra=where_extra, params_extra=params_extra)
    result = []
    for r in rows:
        if not _order_owned_by(r, ids, names, merchant_id=mid or None):
            continue
        entry = _order_entry(r)
        if status == "pending" and entry["status_step"] != 0:
            continue
        if status == "shipped" and entry["status_step"] == 0:
            continue
        result.append(entry)

    # 标记「已申请售后、暂不可发货」的订单，供商家界面置灰发货按钮
    from 售后.returns import open_returns_by_order, ship_block_message
    opens = open_returns_by_order([e["order_id"] for e in result])
    for e in result:
        blk = opens.get(str(e["order_id"]))
        pending_ship = (int(e["status_step"]) == 0)
        e["open_return_id"] = blk.get("id") if blk else ""
        e["open_return_status"] = blk.get("status_text") if blk else ""
        # 只有「本该能发货」的订单才提示阻止原因；已发货的订单不再提发货限制，避免误导
        e["ship_blocked_reason"] = ship_block_message(blk) if (blk and pending_ship) else ""
        e["can_ship"] = pending_ship and not blk

    # 「待发货」筛选只列还需要发货的订单：退货 / 退款已完成、无需再发货的
    # （can_ship=False）不再出现，与商户界面红点的计数口径一致。
    if status == "pending":
        result = [e for e in result if e.get("can_ship")]
    return result

def orders_belong_to_merchant(order_ids, merchant_id, product_ids, product_names):
    """给定一组订单ID，返回其中确实属于该商家的订单ID集合（用于物流物权校验）。"""
    ids_list = [str(x) for x in (order_ids or []) if str(x)]
    if not ids_list:
        return set()
    mid = str(merchant_id or "")
    ids = {str(x) for x in (product_ids or []) if str(x)}
    names = {base_goodsname(n) for n in (product_names or []) if n}
    ensure_logistics()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ph = ",".join(["%s"] * len(ids_list))
            cur.execute(
                f"SELECT id, product_id, goodsname, merchant_id FROM {TABLE} WHERE id IN ({ph})",
                ids_list,
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    owned = set()
    for r in rows:
        if _order_owned_by(r, ids, names, strict=True, merchant_id=mid or None):
            owned.add(str(r["id"]))
    return owned

def get_order_detail(order_id):
    """按订单号查询单条订单（含物流），不存在返回 None。"""
    ensure_logistics()
    oid = _s(order_id)
    if not oid:
        return None
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT o.id, o.goodsname, o.product_id, o.quantity, o.price, o.name, o.user_id, "
                "o.address, o.waybill, o.group_id, o.merchant_id, o.merchant_name, o.create_time, "
                "l.shipped_at, l.estimated_arrival, l.carrier "
                f"FROM {TABLE} o LEFT JOIN `logistics` l ON o.waybill = l.waybill "
                "WHERE o.id=%s",
                (oid,),
            )
            return cur.fetchone()
    finally:
        conn.close()

def ship_orders(order_id, waybill, product_ids, product_names, delay_second=None, merchant_id=None):
    """商家发货：填写 7 位快递单号，把同一次结算中属于该商户的待发货订单一起发出。

    混合下单（一次结算含多个商家）时，只发出属于当前商家的订单，
    其他商家的订单保持待发货、由各自商家分别填单发货。

    返回 (是否成功, 提示信息, 物流 dict 或 None)。
    """
    code = normalize_waybill(waybill)
    if not code:
        return False, "快递单号必须是 7 位数字", None

    order = get_order_detail(order_id)
    if order is None:
        return False, "订单不存在", None

    ids = {str(x) for x in (product_ids or []) if str(x)}
    names = {base_goodsname(n) for n in (product_names or []) if n}
    mid = str(merchant_id or "")
    if not _order_owned_by(order, ids, names, strict=True, merchant_id=mid or None):
        return False, "无权操作该订单", None
    if order.get("waybill"):
        return False, f"该订单已发货（运单号 {order['waybill']}）", None
    if waybill_exists(code):
        return False, f"快递单号 {code} 已被使用，请更换", None

    # 买家已为这笔订单申请售后且尚未了结 → 不允许发货
    # （未签收只能整单退回、原运单号不变；先发货会把售后流程搞乱）
    from 售后.returns import find_blocking_return, open_returns_by_order, ship_block_message
    blocking = find_blocking_return(order_id)
    if blocking:
        return False, ship_block_message(blocking), None

    # 同一次结算（group_id）中属于该商户、且尚未发货的订单一起发出
    targets = [order]
    group_id = _s(order.get("group_id"))
    if group_id:
        candidates = []
        for r in _query_orders(limit=None, where_extra="o.group_id=%s", params_extra=[group_id]):
            if r.get("id") == order.get("id") or r.get("waybill"):
                continue
            if _order_owned_by(r, ids, names, merchant_id=mid or None):
                candidates.append(r)
        # 同组里也有申请了售后的订单时，跳过它们，只发可以发的
        blocked = open_returns_by_order([r.get("id") for r in candidates])
        skipped = [r.get("id") for r in candidates if str(r.get("id")) in blocked]
        targets += [r for r in candidates if str(r.get("id")) not in blocked]
    else:
        skipped = []

    target_ids = [r.get("id") for r in targets]
    conn = get_conn()
    logistics = None
    try:
        with conn.cursor() as cur:
            placeholders = ",".join(["%s"] * len(target_ids))
            # 先按「未发货」条件占住订单行：waybill 已经有值 / 状态不允许的订单不会被覆盖，
            # 并发两个商家（或同一商家双击）时只有一个请求能改成功。
            cur.execute(
                f"UPDATE {TABLE} SET waybill=%s, order_status='shipped' "
                f"WHERE id IN ({placeholders}) AND (waybill IS NULL OR waybill='')",
                [code] + target_ids,
            )
            if cur.rowcount != len(target_ids):
                conn.rollback()
                return False, "订单已被发货或状态不允许", None
            # 物流记录在订单事务提交前写入：失败就整体回滚，
            # 不会出现「物流有了、订单还没发货」的半成品状态。
            ok, msg, logistics = create_logistics(
                target_ids, order.get("user_id"), order.get("name"), order.get("address"),
                delay_second=delay_second, waybill=code,
            )
            if not ok:
                conn.rollback()
                return False, msg, None
        conn.commit()
    except Exception as e:
        conn.rollback()
        return False, f"订单发货失败：{e}", None
    finally:
        conn.close()

    tip = f"已发货：共 {len(target_ids)} 件商品，运单号 {code}"
    if skipped:
        tip += f"；另有 {len(skipped)} 笔因已申请售后未发出（{', '.join(skipped)}）"
    return True, tip, logistics

def confirm_receipt(order_id, user_id):
    """用户确认收货：仅当订单为「待收货(shipped)」时置为「已完成(completed)」。

    返回 (是否成功, 提示, 新状态)。前置：订单必须归属该用户。
    """
    oid = _s(order_id)
    uid = _s(user_id)
    if not oid or not uid:
        return False, "参数缺失", None
    conn = get_conn()
    claim = 0          # 本次是否抢到了「商家入账」名额（1=抢到）
    mid = ""
    amount = 0.0
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, user_id, order_status, waybill, merchant_id, price, quantity, revenue_settled "
                f"FROM {TABLE} WHERE id=%s", (oid,)
            )
            row = cur.fetchone()
            if not row:
                return False, "订单不存在", None
            if str(row.get("user_id")) != uid:
                return False, "只能确认自己的订单", None
            status = str(row.get("order_status") or "pending_shipment")
            if status == "completed":
                return True, "该订单已确认收货", "completed"
            if status == "cancelled":
                return False, "订单已取消，无法确认收货", status
            if status != "shipped":
                return False, "商家尚未发货，暂不能确认收货", status
            cur.execute(
                f"UPDATE {TABLE} SET order_status='completed' WHERE id=%s", (oid,)
            )
            # 记下「真实签收时刻」：售后退货 5 分钟 / 换货 10 分钟窗口以此为起点。
            # 之前窗口起点错用了「预计送达时间」，顾客还没收到就会被告知「已超过 5 分钟」。
            wb = str(row.get("waybill") or "").strip()
            if wb:
                cur.execute(
                    "UPDATE `logistics` SET delivered_at=%s "
                    "WHERE waybill=%s AND delivered_at IS NULL",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), wb),
                )
            # 订单完成：给对应商家余额入账。先用条件更新抢占 revenue_settled 标志，
            # 只有 rowcount==1 的请求才真正加余额 —— 并发 / 重试都不会重复入账。
            mid = str(row.get("merchant_id") or "").strip()
            try:
                amount = float(
                    (Decimal(str(row.get("price") or 0))
                     * Decimal(str(int(row.get("quantity") or 0)))).quantize(Decimal("0.01"))
                )
            except (InvalidOperation, TypeError, ValueError):
                amount = 0.0
            if mid and amount > 0:
                cur.execute(
                    f"UPDATE {TABLE} SET revenue_settled=1 WHERE id=%s AND revenue_settled=0",
                    (oid,),
                )
                claim = cur.rowcount
        conn.commit()
    except Exception as e:
        conn.rollback()
        return False, f"确认收货失败：{e}", None
    finally:
        conn.close()

    if claim:
        try:
            from 公共 import platform_state
            platform_state.credit_revenue(mid, amount, oid, "订单完成入账")
        except Exception as e:
            # 入账失败：把标志改回 0，避免「余额没加、标志却写了」导致永久漏账
            print(f"[order] 商家入账失败，回滚入账标志 order={oid}: {e}", flush=True)
            try:
                c2 = get_conn()
                try:
                    with c2.cursor() as cur2:
                        cur2.execute(
                            f"UPDATE {TABLE} SET revenue_settled=0 WHERE id=%s", (oid,)
                        )
                    c2.commit()
                finally:
                    c2.close()
            except Exception as e2:
                print(f"[order] 回滚入账标志失败 order={oid}: {e2}", flush=True)
            return False, f"已确认收货，但商家入账失败：{e}", "completed"
    return True, "已确认收货，订单完成", "completed"

def cancel_order(order_id, user_id):
    """发货前取消订单：仅当「待发货(pending_shipment)」时可取消。

    返回 (是否成功, 提示, 新状态)。
    """
    oid = _s(order_id)
    uid = _s(user_id)
    if not oid or not uid:
        return False, "参数缺失", None
    conn = get_conn()
    rid = ""
    paid = False
    qty = 0
    sku_id = ""
    refunded = False
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, user_id, order_status, reservation_id, pay_status, "
                f"sku_id, quantity, price, goodsname, product_id, merchant_id, "
                f"merchant_name FROM {TABLE} WHERE id=%s", (oid,)
            )
            row = cur.fetchone()
            if not row:
                return False, "订单不存在", None
            if str(row.get("user_id")) != uid:
                return False, "只能取消自己的订单", None
            status = str(row.get("order_status") or "pending_shipment")
            if status == "cancelled":
                return True, "该订单已取消", "cancelled"
            if status != "pending_shipment":
                return False, "订单已发货或已完成，无法取消", status

            rid = _s(row.get("reservation_id"))
            paid = str(row.get("pay_status") or "") == "paid"
            sku_id = _s(row.get("sku_id"))
            try:
                qty = int(row.get("quantity") or 0)
            except (TypeError, ValueError):
                qty = 0

            # 订单状态与退款流水放在同一事务里：条件更新保证并发只有一个请求能取消成功，
            # 流水用唯一键幂等（重试 / 重复点击不会多记一笔）。
            cur.execute(
                f"UPDATE {TABLE} SET order_status='cancelled', "
                f"pay_status=IF(pay_status='paid','cancelled',pay_status) "
                "WHERE id=%s AND order_status='pending_shipment'",
                (oid,),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, "订单状态已变化（可能已发货），请刷新后重试", None

            if paid:
                try:
                    amount = float(
                        (Decimal(str(row.get("price") or 0))
                         * Decimal(str(qty))).quantize(Decimal("0.01"))
                    )
                except (InvalidOperation, TypeError, ValueError):
                    amount = 0.0
                cur.execute(
                    "INSERT INTO `refund_ledger` "
                    "(id, return_id, order_id, user_id, user_name, owner_id, "
                    "type, amount, channel, status, remark) "
                    "VALUES (%s, %s, %s, %s, %s, %s, 'refund', %s, "
                    "'原路退回(模拟)', 'done', %s) "
                    "ON DUPLICATE KEY UPDATE id=id",
                    ("RF" + datetime.now().strftime("%Y%m%d%H%M%S")
                     + uuid.uuid4().hex[:8].upper(),
                     "CANCEL:" + oid, oid, _s(row.get("user_id")), uid,
                     _s(row.get("merchant_id")), amount,
                     f"未发货取消订单退款：{row.get('goodsname') or ''}"),
                )
                refunded = True
        conn.commit()
    except Exception as e:
        conn.rollback()
        return False, f"取消订单失败：{e}", None
    finally:
        conn.close()

    # 库存处理放在订单事务提交之后：预占释放 / 实物回补各自是独立的库存事务，
    # 失败不影响「订单已取消」这个既成事实，但必须打印并把风险告知调用方，不能静默。
    inventory_note = ""
    from 公共 import async_orders, inventory
    async_rid = async_orders.is_async_reservation(rid)
    if paid:
        if sku_id and qty > 0:
            try:
                if async_rid:
                    ok_r, msg_r = async_orders.restock_async(sku_id, qty)
                else:
                    ok_r, msg_r = inventory.restock(sku_id, qty, reason=f"订单取消退款({oid})")
            except Exception as e:
                ok_r, msg_r = False, str(e)
            if not ok_r:
                print(f"[order] 取消订单后回补库存失败 order={oid}: {msg_r}", flush=True)
                inventory_note = "，库存回补失败，请联系管理员"
    elif rid:
        try:
            if async_rid:
                ok_r, msg_r = async_orders.release_reservation(rid[1:], "用户取消订单")
            else:
                ok_r, msg_r = inventory.release(rid, reason="用户取消订单")
        except Exception as e:
            ok_r, msg_r = False, str(e)
        if not ok_r:
            print(f"[order] 取消订单后释放预占失败 order={oid} rid={rid}: {msg_r}", flush=True)
            inventory_note = "，库存预占释放失败，请联系管理员"

    return True, ("订单已取消，款项原路退回" if refunded else "订单已取消") + inventory_note, "cancelled"
