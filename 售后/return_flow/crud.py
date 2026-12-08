"""退换货单 CRUD、顾客寄回、换货重发、类型变更与申请平台仲裁。"""
from datetime import datetime, timedelta

from 公共.db_config import get_conn
from 物流.waybill import load_default_delay
from 物流.repository import (
    create_logistics,
    ensure_logistics,
    register_return_logistics,
    update_return_logistics_shipped,
    waybill_exists,
)
from 物流.status import parse_datetime, format_datetime
from 售后.order import effective_quantity, base_goodsname, normalize_waybill
from .schema import (
    RETURN_TABLE,
    CARRIER,
    TYPE_TEXTS,
    VALID_TYPES,
    REFUND_STATUS_TEXTS,
    REFUND_TERMINAL,
    RETURN_STATUS_TEXTS,
    RETURN_WAIT_SHIP,
    RETURN_WAIT_RESHIP,
    RETURN_TERMINAL,
    RETURN_ACTIVE,
    ensure_return_table,
)
from .state import (
    _gen_return_id,
    _images_to_json,
    _new_return_waybill,
    format_return_row,
    compute_return_status,
    get_order_with_logistics,
    actually_received,
    check_return_eligibility,
)
from .ledger import record_refund_ledger

def _find_owner_id(order, product_name):
    """找到商品所属商户 ID：优先用下单时的商家快照，再按商品当前归属兜底。"""
    # 下单时已固化商家归属，即使商品后来被删除/转交也不影响售后路由
    mid = str(order.get("merchant_id") or "")
    if mid:
        return mid
    from 公共 import store
    pid = str(order.get("product_id") or "")
    if pid:
        product = store.get_product(pid)
        if product:
            return str(product.get("owner_id") or "")
    name = base_goodsname(product_name)
    for product in store.list_products():
        if base_goodsname(product.get("name")) == name:
            return str(product.get("owner_id") or "")
    return ""

def create_return(order_id, user, reason="", return_type="return", quantity=None, images=None):
    """
    申请退货 / 换货 / 退款：
        - 未发货：退款 / 退货无需理由、无需商家同意、不走仲裁，提交即完成；不允许换货；
          支持按件退（一件一件退，退了就减少可退数量）
        - 已发货但顾客未确认收货（含物流自动标为已签收）：理由必填，可退/换/退款，
          不受时间窗限制，只能「全部退回」，原运单号不变、无需寄回
        - 已确认收货（真实签收）：理由必填；退货 5 分钟内、换货 10 分钟内有效
          （以 delivered_at 为起点）；可申请部分数量退
        - 同一订单允许多次申请，每次都是独立的售后单号；只有顾客已确认收货的订单，
          商家同意 / 平台仲裁支持顾客时才由平台生成 7 位 return_waybill 供寄回
    return_type: "return"（退货） / "exchange"（换货） / "refund"（退款）
    quantity: 本次退/换/退数量；不传则默认剩余全部
    返回 (是否成功, 提示信息, 退换货/退款 dict 或 None)
    """
    if return_type not in VALID_TYPES:
        return_type = "return"
    is_refund = (return_type == "refund")
    type_text = TYPE_TEXTS[return_type]

    ok, msg = ensure_return_table()
    if not ok:
        return False, msg, None

    order = get_order_with_logistics(order_id)
    if order is None:
        return False, "订单不存在", None
    if str(order.get("user_id")) != str(user.get("id")) and not user.get("is_admin"):
        return False, "无权操作该订单", None

    # 校验物流状态与时间窗（退款不限物流状态；退货/换货受时间窗约束）
    eligible, step, _text, tip, received, _received_at = \
        check_return_eligibility(order, return_type)
    reason = str(reason or "").strip()
    if not eligible:
        # 用户改主意时（如已申请换货、现在要退货）：直接把进行中的那笔申请改成新类型，
        # 不重新校验时间窗
        changed, changed_msg, changed_ret = change_active_return_type(
            order_id, return_type, user_id=user.get("id"), reason=reason
        )
        if changed:
            return True, changed_msg, changed_ret
        return False, tip, None

    # 未发货：退款 / 退货都无需理由、无需商家同意、不走仲裁，提交即完成
    unshipped = (step == 0)
    if not unshipped and not reason:
        return False, f"请填写{type_text}理由（无论是否已收货都需要说明原因）", None
    if unshipped and not reason:
        reason = f"商品尚未发货，{type_text}无需理由"

    order_qty = effective_quantity(order)
    product_name = base_goodsname(order.get("goodsname")) or (order.get("goodsname") or "")
    address = order.get("address") or ""
    owner_id = _find_owner_id(order, product_name)
    now = datetime.now()
    if unshipped:
        init_status = "refunded" if is_refund else "done"
    else:
        # 退货 / 换货 / 退款一律先进入「待商家确认」，商家同意后才进入后续环节
        init_status = "requested"

    conn = get_conn()
    order_row = {}
    try:
        with conn.cursor() as cur:
            # 先锁订单行，再算「已申请数量 / 可退额度」：并发申请时后到的一方会等锁，
            # 拿到的是最新额度，避免两个请求都读到旧额度、一起通过校验造成退超。
            cur.execute(
                "SELECT id, quantity, price, pay_status, sku_id, reservation_id, order_status "
                "FROM `order` WHERE id=%s FOR UPDATE",
                (str(order_id),),
            )
            order_row = cur.fetchone() or {}
            try:
                locked_qty = int(order_row.get("quantity") or 0)
            except (TypeError, ValueError):
                locked_qty = 0
            if locked_qty > 0:
                # 以加锁读到的整单数量为准（前面的快照可能已被并发修改）
                order_qty = locked_qty

            # 已申请的退换/退款数量（商家已拒绝的不占额度）
            cur.execute(
                f"SELECT COALESCE(SUM(quantity), 0) AS q FROM {RETURN_TABLE} "
                "WHERE order_id=%s AND status <> 'rejected'",
                (str(order_id),),
            )
            used = int((cur.fetchone() or {}).get("q") or 0)
            remaining = max(0, order_qty - used)
            if remaining <= 0:
                # 数量已被另一笔申请占满（如整单已申请换货）：若用户现在要的是另一种类型，
                # 直接把那笔申请改成新类型，而不是报「已全部申请退换」
                changed, changed_msg, changed_ret = change_active_return_type(
                    str(order_id), return_type, user_id=user.get("id"), reason=reason
                )
                if changed:
                    return True, changed_msg, changed_ret
                return False, f"该订单（{product_name} ×{order_qty}）已全部申请退换", None

            try:
                req = int(quantity) if quantity not in (None, "", 0) else remaining
            except (TypeError, ValueError):
                req = remaining
            if req < 1:
                req = 1

            # 已发货但顾客未真实签收：只能整单退回；未发货（step=0）允许按件退
            if not received and not unshipped and req != order_qty:
                return False, (
                    f"商品已发出但尚未确认收货，只能整单退回（共 {order_qty} 件）；"
                    f"确认收货后才可以申请部分数量退换"
                ), None

            if req > remaining:
                return False, (
                    f"该订单共 {order_qty} 件，已申请 {used} 件，最多还能申请 {remaining} 件"
                ), None

            # 允许同订单多次申请：不再阻止已有进行中的售后单，只要还有可退数量即可
            return_id = _gen_return_id()
            images_json = _images_to_json(images)
            cur.execute(
                f"INSERT INTO {RETURN_TABLE} "
                "(id, order_id, user_id, user_name, goodsname, owner_id, type, quantity, original_waybill, "
                " return_waybill, address, reason, images, carrier, status, create_time) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (return_id, str(order_id), str(user.get("id")), user.get("name"),
                 product_name, owner_id, return_type, req, order.get("waybill"), None,
                 address, reason, images_json, CARRIER, init_status, now),
            )
            if unshipped and req >= order_qty:
                # 未发货整单退回：同一事务内把订单收口为「已取消」，
                # 否则售后已完成、商家却还能继续发货，货物与资金口径就错位了。
                # （部分数量退款不动订单：剩下的商品还要照常发出、钱也还留在订单里。）
                cur.execute(
                    f"UPDATE `order` SET order_status='cancelled' "
                    "WHERE id=%s AND (order_status IS NULL OR order_status='pending_shipment')",
                    (str(order_id),),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return False, "订单状态已变化（可能已发货），请刷新后重试", None
        conn.commit()
    except Exception as e:
        conn.rollback()
        return False, f"{type_text}申请失败：{e}", None
    finally:
        conn.close()

    found, data = get_return(return_id)
    ledger_tip = ""
    if unshipped:
        # 未发货：无需理由、无需商家同意、不走仲裁，提交即完成。
        # 库存与资金收口在这里做（库存模块是独立事务，失败只打印并提示，不反转售后单本身）。
        from 公共 import inventory
        paid = str(order_row.get("pay_status") or "") == "paid"
        full = (req >= order_qty)          # 是否整单退回：只有整单才取消订单 / 释放整张预占
        if paid:
            sku = str(order_row.get("sku_id") or "").strip()
            if sku and req > 0:
                try:
                    ok_s, msg_s = inventory.restock(sku, req, reason=f"未发货退款回补({return_id})")
                except Exception as e:
                    ok_s, msg_s = False, str(e)
                if not ok_s:
                    print(f"[returns] 未发货退款回补库存失败 return={return_id}: {msg_s}", flush=True)
                    ledger_tip += "（库存回补失败，请联系管理员）"
            # 已支付订单才有真实资金退回：记一笔退款流水（唯一键幂等，失败可重放）
            ok_l, msg_l = record_refund_ledger(return_id, remark="未发货提交即完成退款")
            if not ok_l:
                print(f"[returns] 退款流水写入失败 return={return_id}: {msg_l}", flush=True)
                ledger_tip += "（已受理，退款流水稍后重试）"
        elif full:
            # 未支付订单没有真实资金流入：只释放预占，不记退款流水
            # （记了会虚增退款金额并占用该订单的退款额度）
            rid_res = str(order_row.get("reservation_id") or "").strip()
            if rid_res:
                try:
                    ok_r, msg_r = inventory.release(rid_res, reason="未发货退款取消订单")
                except Exception as e:
                    ok_r, msg_r = False, str(e)
                if not ok_r:
                    print(f"[returns] 未支付订单释放预占失败 order={order_id}: {msg_r}", flush=True)
                    ledger_tip += "（库存预占释放失败，请稍后重试或联系管理员）"
        else:
            # 部分数量退款：预占还要留给没退的商品继续发货，不能整张释放
            print(f"[returns] 未发货部分退款，保留剩余商品预占 order={order_id} "
                  f"return={return_id} qty={req}/{order_qty}", flush=True)
        message = (f"商品尚未发货，已直接为你完成{type_text}"
                   f"（订单 {order_id}，{product_name} ×{req}，售后单号 {return_id}）。"
                   f"无需理由、无需商家同意、不走仲裁。{ledger_tip}")
    elif is_refund:
        message = (f"已为订单 {order_id}（{product_name} ×{req}）提交退款申请，"
                   f"等待商家处理（售后单号 {return_id}）")
    elif not received:
        # 未真实签收（含物流自动标为已签收、但顾客没确认收货）：
        # 整单退回、原运单号不变、无需顾客寄回
        message = (f"已为订单 {order_id}（{product_name} ×{req}）提交{type_text}申请，"
                   f"商品尚未确认收货，将整单退回（原运单号 {order.get('waybill') or '—'} 不变，"
                   f"只更新售后状态，无需你寄回），不受 5/10 分钟时间窗限制，"
                   f"等待商家确认（售后单号 {return_id}）")
    else:
        message = (f"已为订单 {order_id}（{product_name} ×{req}）提交{type_text}申请，"
                   f"等待商家确认（售后单号 {return_id}）。商家同意后，平台会生成退货快递单号，"
                   f"请在「我的订单-退换货记录」里填写该单号并点击「我已发出」。")
    return True, message, data

def update_return_waybill(return_id, waybill, user_id=None):
    """把客服给出的快递单号填入订单信息。返回 (是否成功, 提示, dict)。"""
    ok, msg = ensure_return_table()
    if not ok:
        return False, msg, None

    found, row = get_return(return_id)
    if not found:
        return False, "退换货单不存在", None
    if user_id and str(row.get("user_id")) != str(user_id):
        return False, "无权操作该退换货单", None
    if str(row.get("type") or "") != "refund" and \
            str(row.get("status") or "") not in RETURN_WAIT_SHIP:
        return False, f"当前状态为「{row.get('status_text')}」，暂不能填写快递单号", row

    code = str(waybill or "").strip()
    if not code:
        return False, "请填写快递单号", row
    if len(code) > 32:
        return False, "快递单号过长（最多 32 位）", row

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {RETURN_TABLE} SET return_waybill=%s WHERE id=%s",
                (code, return_id),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        return False, f"快递单号保存失败：{e}", None
    finally:
        conn.close()

    found, data = get_return(return_id)
    return True, f"快递单号已保存：{code}", data

def mark_return_shipped(return_id, user_id=None, waybill=None):
    """
    用户点击「我已发出」：记录寄出时间，并按默认等待时间计算预计到仓时间。
    可同时把客服给出的快递单号填入。返回 (是否成功, 提示信息, dict 或 None)
    """
    ok, msg = ensure_return_table()
    if not ok:
        return False, msg, None

    found, row = get_return(return_id)
    if not found:
        return False, "退换货单不存在", None
    if user_id and str(row.get("user_id")) != str(user_id):
        return False, "无权操作该退换货单", None

    if str(row.get("status") or "") not in RETURN_WAIT_SHIP:
        return False, f"当前状态为「{row.get('status_text')}」，无需重复寄出", row

    code = str(waybill or "").strip() or str(row.get("return_waybill") or "").strip()
    if not code:
        return False, "请先填写你寄回的快递单号，再点击「我已发出」", row
    now = datetime.now()
    eta = now + timedelta(seconds=load_default_delay())

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {RETURN_TABLE} SET status='shipping', shipped_at=%s, "
                "estimated_arrival=%s, return_waybill=%s WHERE id=%s",
                (now, eta, code, return_id),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        return False, f"确认寄出失败：{e}", None
    finally:
        conn.close()

    # 同步退货物流：补上发货 / 预计到仓时间，客户与商家都能按单号查到运输状态
    update_return_logistics_shipped(code)

    found, data = get_return(return_id)
    return True, (
        f"已确认寄出（快递单号 {code}），预计 {format_datetime(eta)} 完成退换"
    ), data

def reship_exchange(return_id, waybill, owner_id=None, product_names=None):
    """换货：商家收到顾客寄回的商品后，填写新的 7 位运单号重新发货。

    只有换货单、且寄回件已到仓（shipping 运输中 / received 已签收）时才能操作；
    新运单号会登记进物流表，顾客可继续按新单号查询这次换货的物流。
    返回 (是否成功, 提示信息, dict 或 None)。
    """
    ok, msg = ensure_return_table()
    if not ok:
        return False, msg, None

    found, row = get_return(return_id)
    if not found:
        return False, "售后单不存在", None
    if owner_id is not None and not _owns_return(row, owner_id, product_names):
        return False, "无权处理该售后单", row
    if str(row.get("type") or "") != "exchange":
        return False, "只有换货申请才需要重新发货", row
    if str(row.get("status_code") or "") not in RETURN_WAIT_RESHIP:
        return False, f"该换货单当前为「{row.get('status_text')}」，暂不能重新发货", row

    code = normalize_waybill(waybill)
    if not code:
        return False, "重新发货的快递单号必须是 7 位数字", row
    if code == str(row.get("return_waybill") or "").strip():
        return False, "重新发货请使用新的快递单号（不能与顾客寄回的单号相同）", row
    if waybill_exists(code):
        return False, f"快递单号 {code} 已被使用，请更换", row

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {RETURN_TABLE} SET status='done', reship_waybill=%s WHERE id=%s",
                (code, return_id),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        return False, f"重新发货失败：{e}", None
    finally:
        conn.close()

    # 换货完成（重新发货）不产生退款：货款不退、只是换个货再发一次，
    # 因此这里**不记退款流水**（记了会把换货金额算进退款额，虚增退款并占用退款额度）。
    # 需要留痕的只有状态与新的 reship_waybill，已在上面写入。

    # 新运单登记进物流表：顾客 / 商家都能按新单号查到这次换货的物流
    create_logistics(
        [row.get("order_id")], row.get("user_id"), row.get("user_name"),
        row.get("address"), waybill=code,
    )

    found, data = get_return(return_id)
    return True, f"换货已重新发货（新运单号 {code}），售后单 {return_id} 已完成", data

def get_return(return_id):
    """按退换货单号 / 物流单号查询，返回 (是否找到, dict)。"""
    ok, _ = ensure_return_table()
    if not ok:
        return False, None
    rid = str(return_id or "").strip()
    if not rid:
        return False, None

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT * FROM {RETURN_TABLE} WHERE id=%s OR return_waybill=%s",
                (rid, rid),
            )
            row = cur.fetchone()
    finally:
        conn.close()

    if not row:
        return False, None
    return True, format_return_row(row)

def get_returns_by_user(user_id):
    """查询某用户的全部退换货记录（退货 + 换货）。"""
    ok, _ = ensure_return_table()
    if not ok:
        return []
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT * FROM {RETURN_TABLE} WHERE user_id=%s ORDER BY create_time DESC",
                (str(user_id),),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return [format_return_row(r) for r in rows]

# 这些售后单会阻止商家发货：
#     未签收只能整单退回、原运单号不变，先发货会把售后流程搞乱；
BLOCK_SHIP_STATUSES = (
    "requested", "pending", "approved", "shipping", "arbitrating", "done", "refunded",
)

def open_returns_by_order(order_ids):
    """批量查这些订单里「未了结」的售后单，返回 {订单ID: 售后行}（每单取最新一条）。

    供商家订单列表标记「不可发货」、以及发货接口拦截使用，避免逐单查库。
    """
    ok, _ = ensure_return_table()
    if not ok:
        return {}
    ids = [str(x) for x in (order_ids or []) if str(x or "").strip()]
    if not ids:
        return {}

    ph = ",".join(["%s"] * len(ids))
    sph = ",".join(["%s"] * len(BLOCK_SHIP_STATUSES))
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT * FROM {RETURN_TABLE} WHERE order_id IN ({ph}) "
                f"AND status IN ({sph}) ORDER BY create_time DESC",
                ids + list(BLOCK_SHIP_STATUSES),
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    result = {}
    for row in rows:
        oid = str(row.get("order_id") or "")
        if oid and oid not in result:      # 已按时间倒序，第一条即最新
            result[oid] = format_return_row(row)
    return result

def find_blocking_return(order_id):
    """该订单是否有「未了结」的售后单会阻止发货；有则返回最新一条，否则 None。"""
    return open_returns_by_order([order_id]).get(str(order_id or "").strip())

def ship_block_message(row):
    """阻止发货时给商家的提示。"""
    if not row:
        return ""
    if str(row.get("status_code") or "") in ("done", "refunded"):
        # 未发货订单的退款 / 退货提交即完成，货不用再发了
        return (f"该订单的{row.get('type_text') or '售后'}（{row.get('id')}）已完成，"
                f"无需再发货")
    return (f"该订单已有进行中的{row.get('type_text') or '售后'}申请"
            f"（{row.get('id')}，{row.get('status_text')}），请先处理售后后再发货")

def get_active_return(order_id, user_id=None, types=None):
    """该订单下仍在进行中（未完成 / 未拒绝）的售后单，最新的一条；没有返回 None。

    types 可限定类型，如 ("exchange",) 只看换货申请。
    """
    ok, _ = ensure_return_table()
    if not ok:
        return None
    oid = str(order_id or "").strip()
    if not oid:
        return None

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT * FROM {RETURN_TABLE} WHERE order_id=%s ORDER BY create_time DESC",
                (oid,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    want = set(types) if types else None
    for row in rows:
        rtype = str(row.get("type") or "return")
        if want is not None and rtype not in want:
            continue
        if str(row.get("status") or "") not in RETURN_ACTIVE:
            continue
        if user_id is not None and str(row.get("user_id")) != str(user_id):
            continue
        return format_return_row(row)
    return None

def change_return_type(return_id, new_type, user_id=None, reason=None):
    """把一笔进行中的换货 / 退货申请改成另一种（如：换货 → 退货）。

    只改类型（顺便刷新申请理由），数量、快递单号、进度都不动，也不重新校验
    时间窗与可退数量 —— 用户只是把已经提交的申请换个类型，不需要重新满足申请条件。
    返回 (是否成功, 提示信息, dict 或 None)。
    """
    if new_type not in ("return", "exchange"):
        return False, "只支持在退货 / 换货之间切换类型", None

    ok, msg = ensure_return_table()
    if not ok:
        return False, msg, None

    found, row = get_return(return_id)
    if not found:
        return False, "退换货单不存在", None
    if user_id is not None and str(row.get("user_id")) != str(user_id):
        return False, "无权操作该退换货单", None

    old_type = str(row.get("type") or "return")
    if old_type == "refund":
        return False, "退款申请不能改成退货 / 换货", row
    if old_type == new_type:
        return False, f"该申请已经是{TYPE_TEXTS[new_type]}", row
    if str(row.get("status") or "") not in RETURN_ACTIVE:
        return False, f"该申请当前为「{row.get('status_text')}」，无法再改类型", row

    reason = str(reason or "").strip()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            if reason:
                cur.execute(
                    f"UPDATE {RETURN_TABLE} SET type=%s, reason=%s WHERE id=%s",
                    (new_type, reason, return_id),
                )
            else:
                cur.execute(
                    f"UPDATE {RETURN_TABLE} SET type=%s WHERE id=%s",
                    (new_type, return_id),
                )
        conn.commit()
    except Exception as e:
        conn.rollback()
        return False, f"修改售后类型失败：{e}", None
    finally:
        conn.close()

    found, data = get_return(return_id)
    wb = str(data.get("return_waybill") or "").strip()
    if wb and wb != str(data.get("original_waybill") or "").strip():
        tail = f"凭平台退货单号 {wb} 寄回即可。"
    elif wb:
        tail = f"原运单号 {wb} 不变，退回流程继续生效。"
    else:
        tail = "等待商家确认；商家同意后平台会生成退货快递单号。"
    msg = (
        f"已把订单 {data.get('order_id')}（{data.get('goodsname')} ×{data.get('quantity')}）的"
        f"{TYPE_TEXTS.get(old_type, '售后')}申请改为{TYPE_TEXTS[new_type]}申请"
        f"（售后单号 {return_id}）。{tail}"
    )
    return True, msg, data

def change_active_return_type(order_id, new_type, user_id=None, reason=None):
    """把该订单下进行中的「另一种」售后申请改成 new_type（换货 → 退货 等）。

    没有可改的申请时返回 (False, 提示, None)。
    """
    if new_type not in ("return", "exchange"):
        return False, "只支持在退货 / 换货之间切换类型", None
    other = "exchange" if new_type == "return" else "return"
    active = get_active_return(order_id, user_id=user_id, types=(other,))
    if not active:
        return False, "该订单没有可改类型的进行中申请", None
    return change_return_type(active["id"], new_type, user_id=user_id, reason=reason)

def delete_return(return_id):
    """删除退换货记录（管理员 / 测试用）。"""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM {RETURN_TABLE} WHERE id=%s", (return_id,))
        conn.commit()
        return True, "已删除"
    except Exception as e:
        conn.rollback()
        return False, f"删除失败：{e}"
    finally:
        conn.close()

def request_arbitration(return_id, user_id=None):
    """用户对被商家拒绝的退货/换货申请平台介入仲裁。

    仅当状态为 rejected 时可申请；申请后状态变为 arbitrating（平台仲裁中）。
    返回 (是否成功, 提示, dict)。
    """
    ok, msg = ensure_return_table()
    if not ok:
        return False, msg, None

    found, row = get_return(return_id)
    if not found:
        return False, "退换货单不存在", None
    if user_id and str(row.get("user_id")) != str(user_id):
        return False, "无权操作该退换货单", None
    if str(row.get("status") or "") != "rejected":
        return False, f"当前状态为「{row.get('status_text')}」，无需申请仲裁", row

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {RETURN_TABLE} SET status='arbitrating' WHERE id=%s",
                (return_id,),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        return False, f"申请仲裁失败：{e}", None
    finally:
        conn.close()

    found, data = get_return(return_id)
    return True, f"已提交平台仲裁（售后单号 {return_id}），平台会尽快介入处理", data

