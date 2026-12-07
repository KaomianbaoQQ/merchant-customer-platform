"""售后退款账务流水（cs.refund_ledger）：幂等记账与流水查询。"""
import uuid
from decimal import Decimal, InvalidOperation

from 公共.db_config import get_conn
from 物流.status import format_datetime
from 售后.order import effective_quantity
from .schema import _CENT, ensure_return_table

def record_refund_ledger(return_id, channel="原路退回(模拟)", remark=None):
    """售后单到达资金终态时记一笔退款流水（幂等：同一售后单只记一次）。

    金额 = 原订单单价 × **本次售后单数量**（return_order.quantity，不按整单数量），
    按 Decimal 分位四舍五入，避免 float 误差与「退 1 件却按 3 件记流水」。
    记账前校验「该订单累计已退金额 + 本次金额 ≤ 订单实付（单价 × 整单数量）」，
    并锁住订单行，防止并发退款把额度超发。
    触发点：set_after_sale_status 中退款到「refunded/done」、未签收即时退货、
    create_return 中未发货订单提交即完成的退款。
    返回 (是否成功, 提示信息)。
    """
    rid = str(return_id or "").strip()
    if not rid:
        return False, "缺少售后单号"
    ok, _ = ensure_return_table()
    if not ok:
        return False, "退款流水表未就绪"
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, order_id, user_id, user_name, owner_id, type, quantity "
                f"FROM {RETURN_TABLE} WHERE id=%s",
                (rid,),
            )
            row = cur.fetchone()
            if not row:
                return False, "售后单不存在，无法记退款流水"
            rtype = str(row.get("type") or "return")
            order_id = str(row.get("order_id") or "")
            try:
                qty = int(row.get("quantity") or 0)
            except (TypeError, ValueError):
                qty = 0
            if qty <= 0:
                return False, "售后单数量异常，无法记退款流水"

            price = Decimal("0")
            paid_total = Decimal("0")
            restock_sku = ""
            restock_qty = 0
            if order_id:
                # 锁订单行：额度判断与记账在同一把锁下完成，避免并发超退
                cur.execute(
                    f"SELECT price, quantity, sku_id, pay_status FROM `order` "
                    "WHERE id=%s FOR UPDATE",
                    (order_id,),
                )
                o = cur.fetchone()
                if o:
                    try:
                        price = Decimal(str(o.get("price") or 0))
                    except (InvalidOperation, TypeError, ValueError):
                        price = Decimal("0")
                    try:
                        order_qty = int(o.get("quantity") or 0)
                    except (TypeError, ValueError):
                        order_qty = 0
                    paid_total = (price * order_qty).quantize(_CENT)
                    # 只有「已支付」的订单才真正扣减过实物库存，退款时才有货可回补；
                    # 未支付订单的预占在下单取消时已释放，不能再加一次，否则库存虚增。
                    if str(o.get("pay_status") or "") == "paid":
                        restock_sku = str(o.get("sku_id") or "")
                        restock_qty = qty

            amount = (price * qty).quantize(_CENT)

            # 累计退款额度：该订单已记流水总额 + 本次 ≤ 订单实付金额
            if order_id and paid_total > 0:
                cur.execute(
                    "SELECT COALESCE(SUM(amount), 0) AS s FROM `refund_ledger` WHERE order_id=%s",
                    (order_id,),
                )
                done = cur.fetchone() or {}
                try:
                    refunded_total = Decimal(str(done.get("s") or 0))
                except (InvalidOperation, TypeError, ValueError):
                    refunded_total = Decimal("0")
                if refunded_total + amount > paid_total:
                    conn.rollback()
                    return False, "退款金额超过订单实付，已拒绝"

            ledger_id = "RF" + datetime.now().strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:8].upper()
            # 幂等写入：return_id 上有唯一键 uq_return，重复执行不会多记一笔
            cur.execute(
                "INSERT INTO `refund_ledger` "
                "(id, return_id, order_id, user_id, user_name, owner_id, type, amount, channel, status, remark) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'done', %s) "
                "ON DUPLICATE KEY UPDATE id=id",
                (ledger_id, rid, order_id or None,
                 str(row.get("user_id") or ""), str(row.get("user_name") or ""),
                 str(row.get("owner_id") or ""), rtype, float(amount), channel,
                 remark or f"{TYPE_TEXTS.get(rtype, '售后')}完成退款"),
            )
            inserted = (cur.rowcount == 1)
        conn.commit()

        if inserted and restock_sku and restock_qty > 0:
            # 只有「本次真的新记了一笔流水」才回补库存：重放同一售后单时流水已被唯一键挡掉，
            # 若再 restock 一次会让库存虚增。
            try:
                from 公共 import inventory
                ok_r, msg_r = inventory.restock(restock_sku, restock_qty, reason=f"售后退款回补({rid})")
                if not ok_r:
                    print(f"[returns] 退款回补库存失败 return={rid}: {msg_r}", flush=True)
            except Exception as e:
                print(f"[returns] 退款回补库存异常 return={rid}: {e}", flush=True)
        if not inserted:
            return True, "退款流水已存在，未重复记账"
        return True, f"已记退款流水 {amount} 元"
    except Exception as e:
        conn.rollback()
        print(f"[returns] 退款流水写入失败 return={rid}: {e}", flush=True)
        return False, f"退款流水写入失败：{e}"
    finally:
        conn.close()

def get_refund_ledger(owner_id=None, user_id=None, limit=200):
    """查询退款流水（平台 / 商户 / 顾客视角）。"""
    ok, _ = ensure_return_table()
    if not ok:
        return []
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            where, params = [], []
            if owner_id not in (None, ""):
                where.append("owner_id=%s"); params.append(str(owner_id))
            if user_id not in (None, ""):
                where.append("user_id=%s"); params.append(str(user_id))
            sql = "SELECT * FROM `refund_ledger`"
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY create_time DESC LIMIT %s"
            params.append(int(limit))
            cur.execute(sql, params)
            rows = cur.fetchall()
        for r in rows:
            if r.get("create_time") is not None:
                r["create_time"] = format_datetime(r["create_time"])
        return rows
    finally:
        conn.close()

