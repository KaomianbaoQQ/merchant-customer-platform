"""商户售后审批流转与平台仲裁裁决。"""
from 公共.db_config import get_conn
from 物流.repository import register_return_logistics
from 售后.order import base_goodsname
from .schema import (
    RETURN_TABLE,
    TYPE_TEXTS,
    REFUND_STATUS_TEXTS,
    REFUND_FLOW,
    REFUND_TERMINAL,
    REFUND_TRANSITIONS,
    RETURN_STATUS_TEXTS,
    RETURN_TERMINAL,
    ensure_return_table,
)
from .state import (
    _new_return_waybill,
    format_return_row,
    compute_return_status,
    get_order_with_logistics,
    actually_received,
    next_refund_status,
)
from .ledger import record_refund_ledger
from .crud import get_return

def _owns_return(row, owner_id, product_names=None):
    """判断一条售后单是否属于该商户（优先 owner_id，老数据按商品名兜底）。"""
    if owner_id is not None and str(row.get("owner_id") or "") == str(owner_id):
        return True
    if product_names:
        names = {base_goodsname(n) for n in product_names}
        return base_goodsname(row.get("goodsname")) in names
    return False

_RETURN_LIST_COLUMNS = (
    "id, order_id, user_id, user_name, goodsname, owner_id, type, quantity, "
    "original_waybill, return_waybill, reship_waybill, address, reason, images, "
    "carrier, status, create_time, shipped_at, estimated_arrival, update_time, reject_reason"
)

# owner_id 列是否存在：商家售后列表会被前端轮询，确认一次后缓存，避免每次都查 information_schema
_OWNER_COLUMN_READY = False

def list_returns_for_owner(owner_id, product_names=None, types=None):
    """某个商户的售后单（退货/换货/退款）。types 可传 ("refund",) 只看退款。

    改为在 SQL 里按 owner_id 过滤（不再全表扫描）；老表若没有 owner_id 列，
    退回「按商品名兜底」，但必须带 LIMIT 500，避免把整张表读进内存。
    """
    global _OWNER_COLUMN_READY
    ok, _ = ensure_return_table()
    if not ok:
        return []
    want = list(types) if types else None
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            if not _OWNER_COLUMN_READY:
                _OWNER_COLUMN_READY = _column_exists(cur, "return_order", "owner_id")
            has_owner = _OWNER_COLUMN_READY
            sql = f"SELECT {_RETURN_LIST_COLUMNS} FROM {RETURN_TABLE}"
            where, params = [], []
            if has_owner:
                # 老数据 owner_id 为空：仍带出来，由下面的 _owns_return 按商品归属兜底过滤
                where.append("(owner_id=%s OR owner_id IS NULL OR owner_id='')")
                params.append(str(owner_id))
            if want:
                where.append("type IN (" + ",".join(["%s"] * len(want)) + ")")
                params.extend(want)
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY create_time DESC LIMIT 500"
            cur.execute(sql, params)
            rows = cur.fetchall()
    finally:
        conn.close()

    result = []
    for row in rows:
        # 老数据 owner_id 为空：仍按商品归属兜底一次，避免漏掉历史售后单
        if _owns_return(row, owner_id, product_names):
            result.append(format_return_row(row))
    return result


def set_after_sale_status(return_id, status, owner_id=None, product_names=None,
                          reject_reason=""):
    """商家处理售后单（退货 / 换货 / 退款）。

    退款：requested → returning → delivering → received → refunded（可 rejected），
          status 传 "next" 自动推进；
    退货/换货：requested（待商家确认）→ approved（同意，用户自行寄回）/ rejected（拒绝）。

    拒绝时**必须**填写拒绝理由（reject_reason），说明为什么不通过 —— 该理由会展示给
    顾客，也是顾客申请平台仲裁时平台判定的依据。
    返回 (是否成功, 提示, dict)。
    """
    ok, msg = ensure_return_table()
    if not ok:
        return False, msg, None

    found, row = get_return(return_id)
    if not found:
        return False, "售后单不存在", None
    if owner_id is not None and not _owns_return(row, owner_id, product_names):
        return False, "无权处理该售后单", row

    rtype = str(row.get("type") or "return")
    current = str(row.get("status") or "requested")
    status = str(status or "").strip()

    if rtype == "refund":
        if status == "next":
            status = next_refund_status(current)
        if status not in REFUND_STATUS_TEXTS:
            return False, f"不支持的退款状态：{status}", row
        # 状态机：只允许 REFUND_TRANSITIONS 里列出的流转，refunded/done/cancelled 为终态，
        # 避免「已退款」被商家再点成「运输中」这类回退、重复退款。
        if status not in REFUND_TRANSITIONS.get(current, set()):
            return False, f"状态不允许从「{current}」变为「{status}」", row
    else:
        # 退货 / 换货：只能在「待商家确认」阶段同意或拒绝
        if current != "requested":
            return False, f"该{TYPE_TEXTS.get(rtype, '售后')}单当前为「{row.get('status_text')}」，无需再次确认", row
        if status == "next":
            status = "approved"
        if status not in ("approved", "rejected"):
            return False, f"不支持的{TYPE_TEXTS.get(rtype, '售后')}处理动作：{status}", row

    # 拒绝必须说明理由：该理由要展示给顾客，并作为平台仲裁的判定依据
    reject_reason = str(reject_reason or "").strip()
    if status == "rejected" and not reject_reason:
        return False, f"请填写拒绝理由（说明为什么不通过这次{TYPE_TEXTS.get(rtype, '售后')}申请）", row

    # 商家同意退换货时：只有顾客真实确认收货（delivered_at 有值）才生成寄回单号；
    # 仅因预计送达时间自动标成已签收、但顾客没确认收货的，按未签收口径：
    # 整单退回、原运单号不变、只更新售后状态（用户无需寄回）
    order_received = False
    if status == "approved" and rtype in ("return", "exchange"):
        order_received = actually_received(get_order_with_logistics(row.get("order_id")))

    conn = get_conn()
    ledger_remark = None
    try:
        with conn.cursor() as cur:
            if status == "approved" and rtype in ("return", "exchange"):
                if order_received:
                    # 已签收：平台生成退货快递单号
                    waybill = _new_return_waybill(cur, row.get("user_id"), row.get("address"))
                    cur.execute(
                        f"UPDATE {RETURN_TABLE} SET status=%s, return_waybill=%s "
                        "WHERE id=%s AND status=%s",
                        (status, waybill, return_id, current),
                    )
                else:
                    # 未签收：原运单号不变，直接进入退回运输并按时长自动完成
                    now = datetime.now()
                    eta = now + timedelta(seconds=load_default_delay())
                    cur.execute(
                        f"UPDATE {RETURN_TABLE} SET status='shipping', return_waybill=%s, "
                        "shipped_at=%s, estimated_arrival=%s WHERE id=%s AND status=%s",
                        (str(row.get("original_waybill") or "").strip() or None,
                         now, eta, return_id, current),
                    )
                    # 未签收即时退货：货款直接退回，等状态更新成功后再记流水（见下方事务外处理）
                    ledger_remark = "未签收即时退货退款"
                if cur.rowcount != 1:
                    conn.rollback()
                    return False, "该售后单已被他人处理", row
            else:
                cur.execute(
                    f"UPDATE {RETURN_TABLE} SET status=%s, reject_reason=%s "
                    "WHERE id=%s AND status=%s",
                    (status, reject_reason or str(row.get("reject_reason") or ""),
                     return_id, current),
                )
                if cur.rowcount != 1:
                    # 乐观并发：别人已经把这单改走了（如另一商户 / 另一标签页）
                    conn.rollback()
                    return False, "该售后单已被他人处理", row
        conn.commit()
    except Exception as e:
        conn.rollback()
        return False, f"售后状态更新失败：{e}", None
    finally:
        conn.close()

    # 退款流水：只在资金终态 / 未签收即时退货时记一笔。放事务外调用（独立连接），
    # 失败不能静默：打印服务端日志，并在提示里说明「已受理，流水稍后重试」。
    ledger_tip = ""
    need_ledger = (rtype == "refund" and status in ("refunded", "done")) or \
                  (rtype in ("return", "exchange") and status == "done") or \
                  bool(ledger_remark)
    if need_ledger:
        ok_l, msg_l = record_refund_ledger(return_id, remark=ledger_remark)
        if not ok_l:
            print(f"[returns] 退款流水写入失败 return={return_id}: {msg_l}", flush=True)
            ledger_tip = f"；但{msg_l}，请稍后重试或联系平台"

    if status == "approved" and rtype in ("return", "exchange") and order_received:
        register_return_logistics(
            waybill, [row.get("order_id")], row.get("user_id"),
            row.get("user_name"), row.get("address"),
        )

    found, data = get_return(return_id)
    return True, f"售后单 {return_id} 已更新为「{data.get('status_text')}」{ledger_tip}", data

# 兼容旧名称
def set_refund_status(return_id, status, owner_id=None, product_names=None):
    return set_after_sale_status(
        return_id, status, owner_id=owner_id, product_names=product_names
    )

def list_arbitrations():
    """全部「平台仲裁中」的售后单（最新在前）。"""
    ok, _ = ensure_return_table()
    if not ok:
        return []
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT * FROM {RETURN_TABLE} WHERE status='arbitrating' "
                "ORDER BY update_time DESC"
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return [format_return_row(r) for r in rows]

def search_returns(keyword="", status=None, limit=200):
    """平台侧按关键词查售后单（含「平台仲裁中」），便于仲裁期间核查进度。

    keyword 模糊匹配 售后单号 / 原订单号 / 顾客姓名 / 商品名；
    status 可指定状态（如 "arbitrating"）；都为空时返回最近的全部记录。
    """
    ok, _ = ensure_return_table()
    if not ok:
        return []
    kw = str(keyword or "").strip()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            sql = f"SELECT * FROM {RETURN_TABLE}"
            params = []
            if kw:
                sql += (" WHERE id LIKE %s OR order_id LIKE %s OR user_name LIKE %s "
                        "OR goodsname LIKE %s OR return_waybill LIKE %s")
                params = [f"%{kw}%"] * 5
            sql += " ORDER BY update_time DESC LIMIT %s"
            params.append(int(limit))
            cur.execute(sql, params)
            rows = cur.fetchall()
    finally:
        conn.close()

    items = [format_return_row(r) for r in rows]
    st = str(status or "").strip()
    if st:
        items = [r for r in items if str(r.get("status_code") or "") == st]
    return items

def resolve_arbitration(return_id, favor_user=True, note=""):
    """平台处理一笔「仲裁中」的售后单。

    favor_user=True  支持顾客：等价于商家同意，退货 / 换货 / 退款口径一致 ——
                     已确认收货（真实签收） → 平台生成 7 位退货单号，状态置为
                     「商家已同意，请凭平台退货单号寄出」，等买家填单号寄出；
                     未确认收货（含自动标为已签收） → 原运单号不变、整单退回、
                     无需寄回；
    favor_user=False 支持商家：维持商家拒绝，必须填写 note（拒绝理由，展示给顾客）。

    note 会追加到 reason 的「【平台仲裁】…」里。
    返回 (是否成功, 提示信息, dict 或 None)。
    """
    ok, msg = ensure_return_table()
    if not ok:
        return False, msg, None

    found, row = get_return(return_id)
    if not found:
        return False, "售后单不存在", None
    if str(row.get("status") or "") != "arbitrating":
        return False, f"该售后单当前为「{row.get('status_text')}」，不在仲裁中", row

    note = str(note or "").strip()
    reason = str(row.get("reason") or "")
    if note:
        reason = (reason + "\n" if reason else "") + f"【平台仲裁】{note}"

    if not favor_user:
        # 判定支持商家：维持拒绝，并把平台给出的理由记为拒绝理由展示给顾客
        if not note:
            return False, "判定支持商家必须填写理由（说明为什么不通过）", row
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {RETURN_TABLE} SET status='rejected', reason=%s, "
                    "reject_reason=%s WHERE id=%s",
                    (reason, note or str(row.get("reject_reason") or ""), return_id),
                )
            conn.commit()
        except Exception as e:
            conn.rollback()
            return False, f"仲裁处理失败：{e}", None
        finally:
            conn.close()
        found, data = get_return(return_id)
        return True, f"已判定支持商家（售后单 {return_id} 维持拒绝），顾客可继续申诉", data

    #   只有顾客真实确认收货才生成寄回单号；自动标为已签收但未确认收货的
    #   → 原运单号不变，整单退回（无需买家寄回）。
    order = get_order_with_logistics(row.get("order_id"))
    order_received = actually_received(order)
    waybill = ""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            if order_received:
                waybill = _new_return_waybill(cur, row.get("user_id"), row.get("address"))
                cur.execute(
                    f"UPDATE {RETURN_TABLE} SET status='approved', return_waybill=%s, "
                    "reject_reason='', reason=%s WHERE id=%s",
                    (waybill, reason, return_id),
                )
            else:
                now = datetime.now()
                eta = now + timedelta(seconds=load_default_delay())
                waybill = str(row.get("original_waybill") or "").strip()
                cur.execute(
                    f"UPDATE {RETURN_TABLE} SET status='shipping', return_waybill=%s, "
                    "shipped_at=%s, estimated_arrival=%s, reject_reason='', reason=%s "
                    "WHERE id=%s",
                    (waybill or None, now, eta, reason, return_id),
                )
        conn.commit()
    except Exception as e:
        conn.rollback()
        return False, f"仲裁处理失败：{e}", None
    finally:
        conn.close()

    if order_received and waybill:
        register_return_logistics(
            waybill, [row.get("order_id")], row.get("user_id"),
            row.get("user_name"), row.get("address"),
        )

    found, data = get_return(return_id)
    if order_received:
        tip = (f"已判定支持顾客（售后单 {return_id}），平台已生成退货单号 {waybill}，"
               f"请在「我的订单 - 退换货记录」中凭该单号点「我已发出」寄回")
    else:
        tip = (f"已判定支持顾客（售后单 {return_id}），商品未签收，"
               f"原运单号 {waybill or '—'} 不变，将整单退回")
    return True, tip, data
