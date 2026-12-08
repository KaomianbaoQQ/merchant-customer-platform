"""订单创建、支付、基础 CRUD 与 Dify 工作流操作执行。"""
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation

from 公共.db_config import get_conn, get_read_conn
from 物流.status import format_datetime
from .schema import TABLE, ORDER_STATUS_TEXTS, ensure_tables, _write_log
from .helpers import (
    _gen_id, _s, effective_quantity, base_goodsname, normalize_waybill, order_status,
)

def get_order_owner(order_id):
    """
    查询某个订单属于哪个用户，返回 user_id（字符串）；订单不存在返回 None。
    main.py 用它做"只能操作自己订单"的前置校验。
    """
    oid = _s(order_id)
    if not oid:
        return None
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT user_id FROM {TABLE} WHERE id=%s", (oid,))
            row = cur.fetchone()
            return str(row["user_id"]) if row and row["user_id"] is not None else None
    finally:
        conn.close()

def get_orders_by_user(user_id, limit=None):
    """
    查询某个用户自己的订单，LEFT JOIN cs.logistics 带出运单号与物流状态。
    按创建时间倒序（第一条最新）。limit=None 表示取全部订单。
    返回 [{"id","goodsname","address","waybill","create_time","update_time",
            "status_step","status_text","carrier"}, ...]
    """
    ensure_logistics()
    sql = (
        "SELECT o.id, o.goodsname, o.product_id, o.sku_id, o.sku_name, o.quantity, o.price, "
        "o.name, o.user_id, o.address, o.waybill, o.order_status, o.pay_status, "
        "o.group_id, o.merchant_id, o.merchant_name, o.create_time, o.update_time, "
        "l.shipped_at, l.estimated_arrival, l.delivered_at, l.carrier "
        f"FROM {TABLE} o LEFT JOIN `logistics` l ON o.waybill = l.waybill "
        "WHERE o.user_id=%s ORDER BY o.create_time DESC"
    )
    params = [str(user_id)]
    if limit:
        sql += " LIMIT %s"
        params.append(int(limit))

    rows = []       # 预初始化：下面查询/取数任一步异常时不会 UnboundLocalError
    conn = get_read_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
            # 每单已申请的退货/换货数量
            cur.execute(
                "SELECT order_id, COALESCE(SUM(quantity), 0) AS q FROM `return_order` "
                "WHERE user_id=%s AND NOT (`type`='refund' AND `status`='rejected') "
                "GROUP BY order_id",
                (str(user_id),),
            )
            returned = {r["order_id"]: int(r["q"] or 0) for r in cur.fetchall()}
    except Exception:
        returned = {}
    finally:
        conn.close()

    for r in rows:
        step, text = order_status(r)
        r["status_step"] = step
        r["status_text"] = text
        os_ = str(r.get("order_status") or "pending_shipment")
        r["order_status"] = os_
        r["order_status_text"] = ORDER_STATUS_TEXTS.get(os_, "未知")
        qty = effective_quantity(r)
        used = returned.get(r.get("id"), 0)
        r["quantity"] = qty
        r["returned_quantity"] = used
        r["returnable_quantity"] = max(0, qty - used)
        for k in ("create_time", "update_time"):
            if r.get(k) is not None:
                r[k] = str(r[k])
        for k in ("shipped_at", "estimated_arrival", "delivered_at"):
            if r.get(k) is not None:
                r[k] = format_datetime(r[k])
    return rows

def build_user_orders(user, limit=None):
    """
    把当前用户的【全部】订单（含运单号 / 物流状态）整理成文本，随工作流入参上传。
    无论用户输入什么，售后都会带上全部订单，避免用户说"退款/退换货"时搞不清是哪一单。
    带显式序号（1 = 最新），降低 LLM 误判概率。
    """
    if user["is_admin"]:
        return "（管理员账号：可操作全部订单，未上传订单列表；请按用户给出的订单号或商品名操作）"

    orders = get_orders_by_user(user["id"], limit=limit)
    if not orders:
        return "[]（该用户当前没有任何订单）"

    items = []
    for i, o in enumerate(orders, 1):
        items.append({
            "序号": i,
            "订单号": o["id"],
            "商品": o["goodsname"],
            "下单时间": o.get("create_time"),
            "运单号": o.get("waybill"),
            "承运商": o.get("carrier") or "",
            "物流状态": o.get("status_text"),
            "状态档位": o.get("status_step"),
            "发货时间": o.get("shipped_at") or "",
            "预计送达": o.get("estimated_arrival") or "",
            "实际签收时间": o.get("delivered_at") or "",
        })
    text = json.dumps(items, ensure_ascii=False)
    text += "（这是该用户全部订单，已按创建时间倒序：序号 1 为最新；" \
            "用户提到退款/退货/换货时，请根据此列表确认具体订单，不要反问是哪一单。" \
            "物流状态档位 0待发货/1已发货/2运输中/3派送中/4已签收 是按「预计送达时间」自动推算的；" \
            "只有「实际签收时间」非空才代表顾客真的签收了，" \
            "「预计送达」只是估算，不能据此判定退货超过 5 分钟 / 换货超过 10 分钟。）"
    return text

def insert_order(op, operator, scope_user_id=None):
    """scope_user_id 这里用不到：新增时的操作人本来就取自当前登录用户。"""
    order_id = _s(op.get("insert_id"))
    goods = _s(op.get("insert_goodsname"))

    # 至少要有一个可识别信息，否则就是空指令（如"随便新增点东西"）
    if not order_id and not goods:
        return False, "新增失败：insert_id 与 insert_goodsname 均为空，无法新增", None

    if not order_id:
        order_id = _gen_id()

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT id FROM {TABLE} WHERE id=%s", (order_id,))
            if cur.fetchone():
                return False, f"新增失败：记录ID {order_id} 已存在", None
            cur.execute(
                f"INSERT INTO {TABLE} (id, goodsname, name, user_id, role) "
                "VALUES (%s, %s, %s, %s, %s)",
                (order_id, goods, operator.get("name"),
                 operator.get("id"), operator.get("role")),
            )
            _write_log(cur, "insert", order_id, goods, None, operator)
        conn.commit()
        data = {"id": order_id, "goodsname": goods,
                "name": operator.get("name"), "user_id": operator.get("id"),
                "role": operator.get("role")}
        return True, f"新增成功：ID={order_id}，商品={goods or '(空)'}", data
    except Exception as e:
        conn.rollback()
        return False, f"新增失败：{e}", None
    finally:
        conn.close()

def create_checkout_orders(items, operator, address, waybill=None, phone=None,
                           receiver_name=None, group_id=None, lines=None,
                           reservation_id=None):
    """
    电商「去结算」时把一个购物袋拆成多条 order 记录写入 cs.order。

    items: [{"name": "笔记本电脑", "qty": 1, "price": 5299, "product_id": "...", "sku_id": "..."}, ...]
           name/price/sku_id 仅作回显参考，**以下单时商品库的权威数据为准**（防止前端改价）。
    operator: {"name": "张三", "id": "1", "role": "user"}
    address:  收货地址（写入 order.address）
    waybill:  运单号（前台下单留空，由商家发货时填写）
    phone:    收货人电话（写入 order.phone）
    receiver_name: 收货人姓名（不传则用 operator.name）
    lines:    已由 公共/inventory.py 校验并合并的下单项（按 SKU 拆分），不传则内部自行规范化
    group_id / reservation_id: 一次结算的分组号与库存预占单号

    同一次结算的订单共用一个 group_id；每个 SKU 各自一条订单，
    商家在后台只能看到并发本店商品，实现混合下单、分商家发货。
    返回 (是否成功, 提示, [订单ID, ...])
    """
    ok, msg = ensure_tables()
    if not ok:
        return False, msg, []

    items = items or []
    if not items:
        return False, "下单失败：购物袋为空", []
    if len(address or "") > 255:
        return False, "收货地址过长（最多 255 字）", []

    if lines is None:
        from 公共 import inventory
        ok, msg, lines = inventory.normalize_order_items(items)
        if not ok:
            return False, msg, []
    if not lines:
        return False, "下单失败：购物袋为空", []

    # 真实预占库存：本次结算未携带预占单号时，按 SKU 原子预占（防超卖）。
    # 预占失败（某 SKU 可售不足）直接拦截下单，并给出具体 SKU 与可用量。
    if reservation_id is None:
        from 公共 import inventory
        ok_res, msg_res, rid, _ = inventory.reserve(
            items, user_id=operator.get("id"),
        )
        if not ok_res:
            return False, msg_res, []
        reservation_id = rid
    elif str(reservation_id).startswith("R"):
        # 只有本地库存预占单（R 开头）才校验存在性与归属；
        # 分布式 Worker 传的是 Redis 侧的 "poc:xxx" 预占号，库里查不到，校验了会拒掉全部异步下单。
        from 公共 import inventory
        info = inventory.get_reservation(reservation_id)
        if not info:
            return False, "库存预占单不存在或已失效，请重新下单", []
        if str(info.get("user_id") or "") != str(operator.get("id") or ""):
            return False, "库存预占单不属于当前用户，无法下单", []
        if str(info.get("status") or "") != "reserved":
            return False, f"库存预占单已处理（{info.get('status')}），请重新下单", []

    group_id = group_id or ("G" + uuid.uuid4().hex[:12])
    order_ids = []
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            for line in lines:
                product = line["product"]
                qty = min(int(line["qty"]), 999)
                goods = line["name"]
                price = float(line["price"] or 0)
                pid = line["product_id"]
                merchant_id = str(product.get("owner_id") or "")
                merchant_name = str(product.get("owner_name") or "")

                order_id = _gen_id()
                rname = _s(receiver_name) or _s(operator.get("name"))
                cur.execute(
                    f"INSERT INTO {TABLE} "
                    "(id, goodsname, product_id, sku_id, sku_name, name, user_id, role, "
                    "address, phone, waybill, group_id, reservation_id, pay_status, "
                    "merchant_id, merchant_name, quantity, price) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                    "%s, %s, %s, %s)",
                    (order_id, goods, pid, line["sku_id"], line["sku_name"], rname,
                     operator.get("id"), operator.get("role"), address, phone, waybill,
                     group_id, reservation_id, "unpaid",
                     merchant_id or None, merchant_name or None, qty, price),
                )
                _write_log(cur, "insert", order_id, goods, None, operator)
                order_ids.append(order_id)
        conn.commit()
        total_qty = sum(int(x["qty"]) for x in lines)
        shop_count = len({str(x["product"].get("owner_id") or "") for x in lines})
        if shop_count > 1:
            tip = f"下单成功：共 {total_qty} 件商品，将由 {shop_count} 家店铺分别发货"
        else:
            tip = f"下单成功：共 {total_qty} 件商品，等待商家发货"
        return True, tip, order_ids
    except Exception as e:
        conn.rollback()
        # 订单没落库：把本次预占释放掉，否则库存会被锁到 TTL 到期（预占泄漏）。
        # 只处理本地预占单（R 开头）；分布式 Worker 的 "poc:xxx" 由 Worker 自己释放。
        rid_release = _s(reservation_id)
        if rid_release.startswith("R"):
            try:
                from 公共 import inventory
                ok_rel, msg_rel = inventory.release(rid_release, reason="下单失败回滚")
                if not ok_rel:
                    print(f"[order] 下单失败后释放预占失败 rid={rid_release}: {msg_rel}", flush=True)
            except Exception as e2:
                print(f"[order] 下单失败后释放预占异常 rid={rid_release}: {e2}", flush=True)
        return False, f"下单失败：{e}", []
    finally:
        conn.close()

def find_orders_by_reservation(reservation_id):
    """按预占单号查已落库的订单 ID（异步 Worker 重投幂等用）。"""
    rid = _s(reservation_id)
    if not rid:
        return []
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id FROM {TABLE} WHERE reservation_id=%s ORDER BY create_time, id",
                (rid,),
            )
            return [str(r["id"]) for r in (cur.fetchall() or [])]
    except Exception:
        return []
    finally:
        conn.close()

def set_pay_status(reservation_id, status):
    """按库存预占单号批量更新一次结算的订单支付状态。"""
    rid = _s(reservation_id)
    if not rid or status not in ("paid", "cancelled", "unpaid"):
        return False
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {TABLE} SET pay_status=%s WHERE reservation_id=%s",
                (status, rid),
            )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        return False
    finally:
        conn.close()

def pay_by_order(order_id, user_id=None):
    """模拟支付成功：把该订单所在结算组（同 reservation_id）置为已支付，
    并确认库存预占（locked→sold）。不接真网关，仅作演示。

    返回 (是否成功, 提示)。
    """
    oid = _s(order_id)
    if not oid:
        return False, "缺少订单号"
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, reservation_id, user_id, pay_status, order_status "
                f"FROM {TABLE} WHERE id=%s",
                (oid,),
            )
            row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return False, "订单不存在"
    rid = row.get("reservation_id")
    if not rid:
        return False, "该订单无库存预占记录，无法完成支付"
    if user_id and str(row.get("user_id") or "") != str(user_id):
        return False, "无权支付他人的订单"
    if str(row.get("pay_status") or "") == "paid":
        return True, "该订单已支付，无需重复支付"
    # 已取消 / 已完成的订单不能再支付，否则钱收了货也没了（或重复入账）
    if str(row.get("order_status") or "") in ("cancelled", "completed"):
        return False, "订单已取消或已完成，不能支付"
    if not set_pay_status(rid, "paid"):
        return False, "支付状态更新失败"
    from 公共 import async_orders, inventory
    # 异步主链路的预占号以 A 开头：库存实时量在独立缓存里，账面由后台同步。
    if async_orders.is_async_reservation(rid):
        ok_c, msg_c = async_orders.confirm_reservation(rid[1:])
    else:
        ok_c, msg_c = inventory.confirm(rid)
    if not ok_c:
        # 预占已失效（如超时释放），回滚支付状态并提示重新下单
        set_pay_status(rid, "unpaid")
        return False, "库存预占已失效（可能已超时），请重新下单：" + str(msg_c)
    return True, "支付成功，库存已扣减"

def delete_order(op, operator, scope_user_id=None):
    order_id = _s(op.get("delete_id"))
    goods = _s(op.get("delete_goodsname"))

    if not order_id and not goods:
        return False, "删除失败：delete_id 与 delete_goodsname 均为空，无法定位记录", None

    where, params = [], []
    if order_id:
        where.append("id=%s")
        params.append(order_id)
    if goods:
        where.append("goodsname=%s")
        params.append(goods)
    # 非管理员：只能删自己的订单（SQL 层面兜底）
    if scope_user_id is not None:
        where.append("user_id=%s")
        params.append(scope_user_id)
    cond = " AND ".join(where)
    desc = "，".join(filter(None, [
        f"ID={order_id}" if order_id else "",
        f"商品={goods}" if goods else "",
        "仅限本人订单" if scope_user_id is not None else "",
    ]))

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT id, goodsname FROM {TABLE} WHERE {cond}", params)
            rows = cur.fetchall()
            if not rows:
                return False, f"删除失败：未找到匹配记录（{desc}）", None
            cur.execute(f"DELETE FROM {TABLE} WHERE {cond}", params)
            for row in rows:
                _write_log(cur, "delete", row.get("id"), row.get("goodsname"), None, operator)
        conn.commit()
        return True, f"删除成功：共删除 {len(rows)} 条记录（{desc}）", rows
    except Exception as e:
        conn.rollback()
        return False, f"删除失败：{e}", None
    finally:
        conn.close()

def update_order(op, operator, scope_user_id=None):
    order_id = _s(op.get("update_id"))
    goods = _s(op.get("update_goodsname"))

    if not order_id:
        return False, "更新失败：缺少记录ID(update_id)", None
    if not goods:
        return False, "更新失败：缺少新商品名称(update_goodsname)", None

    # 非管理员：只能改自己的订单（SQL 层面兜底）
    where = "id=%s" + (" AND user_id=%s" if scope_user_id is not None else "")
    find_params = [order_id] + ([scope_user_id] if scope_user_id is not None else [])

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT id, goodsname FROM {TABLE} WHERE {where}", find_params)
            row = cur.fetchone()
            if not row:
                extra = "（或不属于当前用户）" if scope_user_id is not None else ""
                return False, f"更新失败：记录ID {order_id} 不存在{extra}", None
            cur.execute(
                f"UPDATE {TABLE} SET goodsname=%s WHERE {where}",
                (goods,) + tuple(find_params),
            )
            _write_log(cur, "update", order_id, goods, row.get("goodsname"), operator)
        conn.commit()
        data = {"id": order_id, "旧商品": row.get("goodsname"), "新商品": goods}
        return True, f"更新成功：ID={order_id}，{row.get('goodsname')} → {goods}", data
    except Exception as e:
        conn.rollback()
        return False, f"更新失败：{e}", None
    finally:
        conn.close()

def select_order(op, operator, scope_user_id=None):
    order_id = _s(op.get("query_id"))
    goods = _s(op.get("query_goodsname"))

    where, params = [], []
    if order_id:
        where.append("o.id=%s")
        params.append(order_id)
    if goods:
        where.append("o.goodsname LIKE %s")
        params.append(f"%{goods}%")
    # 非管理员：只能看自己的订单
    if scope_user_id is not None:
        where.append("o.user_id=%s")
        params.append(scope_user_id)
    cond = (" WHERE " + " AND ".join(where)) if where else ""

    ensure_logistics()

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT o.id, o.goodsname, o.quantity, o.name, o.user_id, o.role, o.address, o.waybill, "
                f"o.create_time, o.update_time, l.shipped_at, l.estimated_arrival, l.carrier "
                f"FROM {TABLE} o LEFT JOIN `logistics` l ON o.waybill = l.waybill"
                f"{cond} ORDER BY o.create_time DESC LIMIT 100",
                params,
            )
            rows = cur.fetchall()
        for r in rows:
            r["status_step"], r["status_text"] = order_status(r)
            r["quantity"] = effective_quantity(r)
            for k in ("create_time", "update_time"):
                if r.get(k) is not None:
                    r[k] = str(r[k])
            for k in ("shipped_at", "estimated_arrival"):
                if r.get(k) is not None:
                    r[k] = format_datetime(r[k])
        desc = "，".join(filter(None, [
            f"ID={order_id}" if order_id else "",
            f"商品包含\"{goods}\"" if goods else "",
            "仅限本人订单" if scope_user_id is not None else "",
        ])) or "全部记录"
        if not rows:
            return True, f"查询完成：无匹配记录（{desc}）", []
        tip = "（最多返回100条）" if len(rows) >= 100 else ""
        return True, f"查询成功：共 {len(rows)} 条记录{tip}（{desc}）", rows
    except Exception as e:
        return False, f"查询失败：{e}", None
    finally:
        conn.close()

OPERATIONS = {
    "insert": insert_order,
    "delete": delete_order,
    "update": update_order,
    "select": select_order,
}

def execute_ops(ops_list, user_name="", user_id="", user_role=""):
    """
    按序执行 Dify 返回的 ops 数组，返回结果列表：
    [{"index": 1, "operate": "insert", "success": True, "message": "...", "data": {...}}, ...]

    权限：user_role 不是 admin 时，scope_user_id=当前用户ID，
    增删改查都会被限制在"自己的订单"范围内（SQL 层面兜底）。
    """
    results = []
    if not ops_list:
        return results

    ok, msg = ensure_tables()
    if not ok:
        return [{"index": 0, "operate": "-", "success": False, "message": msg, "data": None}]

    operator = {"name": user_name, "id": user_id, "role": user_role}
    scope_user_id = None if _s(user_role).lower() == "admin" else _s(user_id)

    for idx, op in enumerate(ops_list, 1):
        operate = _s(op.get("operate")).lower() if isinstance(op, dict) else ""
        func = OPERATIONS.get(operate)
        if func is None:
            results.append({
                "index": idx, "operate": operate or "(空)", "success": False,
                "message": f"不支持的操作类型：{operate or '(空)'}，仅支持 insert/delete/update/select",
                "data": None,
            })
            continue
        try:
            success, message, data = func(op, operator, scope_user_id)
        except Exception as e:
            success, message, data = False, f"执行异常：{e}", None
        results.append({
            "index": idx, "operate": operate,
            "success": success, "message": message, "data": data,
        })

    return results

