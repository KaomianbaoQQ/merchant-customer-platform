"""退换货辅助工具、格式化与状态/资格判定状态机。"""
import json
import uuid
from datetime import datetime, timedelta

from 公共.db_config import get_conn
from 物流.waybill import generate_7digit
from 物流.repository import waybill_exists
from 物流.status import parse_datetime, format_datetime
from 售后.order import order_status
from .schema import (
    CARRIER,
    TYPE_TEXTS,
    VALID_TYPES,
    REFUND_STATUS_TEXTS,
    REFUND_FLOW,
    RETURN_STATUS_TEXTS,
    RETURN_WINDOW_MINUTES,
    EXCHANGE_WINDOW_MINUTES,
)

def _gen_return_id():
    return "RE" + datetime.now().strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:8].upper()

def _images_to_json(images):
    """把上传得到的图片 URL 列表规整成 JSON 字符串；非法值返回 None（不写库）。"""
    if not images:
        return None
    if isinstance(images, str):
        import json as _json
        try:
            images = _json.loads(images)
        except Exception:
            images = [images]
    if not isinstance(images, (list, tuple)):
        return None
    urls = [str(x).strip() for x in images if str(x or "").strip()]
    if not urls:
        return None
    import json as _json
    return _json.dumps(urls, ensure_ascii=False)

def _parse_images(raw):
    """把 images 字段（JSON 字符串 / 列表 / None）解析成 URL 列表。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x or "").strip()]
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        import json as _json
        try:
            data = _json.loads(s)
        except Exception:
            return [s]
        if isinstance(data, (list, tuple)):
            return [str(x).strip() for x in data if str(x or "").strip()]
        return [s]
    return []

def _new_return_waybill(cur, user_id, address):
    """生成一个不与现有运单 / 物流冲突的 7 位新物流单号"""
    uid = int(user_id) if str(user_id).strip().isdigit() else 0
    for i in range(20):
        salt = (address or "") + "#" + str(i)
        waybill = f"{generate_7digit(uid, salt):07d}"
        cur.execute(f"SELECT id FROM {RETURN_TABLE} WHERE return_waybill=%s", (waybill,))
        if cur.fetchone():
            continue
        cur.execute("SELECT waybill FROM `logistics` WHERE waybill=%s", (waybill,))
        if cur.fetchone():
            continue
        return waybill
    return f"{generate_7digit(uid, address or ''):07d}"

def format_return_row(row):
    """补上动态状态 / 类型文案，并把时间格式化为 ISO 字符串。"""
    code, text = compute_return_status(row)
    row["status_code"] = code
    row["status_text"] = text
    row["type_text"] = TYPE_TEXTS.get(str(row.get("type") or "return"), "退货")
    row["reject_reason"] = str(row.get("reject_reason") or "")
    row["images"] = _parse_images(row.get("images"))
    try:
        row["quantity"] = int(row.get("quantity") or 1)
    except (TypeError, ValueError):
        row["quantity"] = 1
    for key in ("create_time", "shipped_at", "estimated_arrival", "update_time"):
        if row.get(key) is not None:
            row[key] = format_datetime(row[key])
    return row


def compute_return_status(row, now=None):
    """状态文案。

    文案唯一来源是 RETURN_STATUS_TEXTS / REFUND_STATUS_TEXTS，避免同一状态两套说法
    （例如 approved 只能有一种写法：「商家已同意，请凭平台退货单号寄出」）。

    退货/换货：shipping 会按「预计到仓时间」动态判定 ——
        退货到仓即 done；换货到仓先变 received（商家已签收，等重新发货），
        商家填了新运单号后才 done。
    退款：由商家处理驱动（returning/delivering/received/refunded）。
    """
    status = str(row.get("status") or "requested")
    rtype = str(row.get("type") or "return")
    if rtype == "refund":
        return status, REFUND_STATUS_TEXTS.get(status, "待商家处理")

    # shipping 要按「预计到仓时间」动态判定是否已完成，不能直接查表返回
    if status != "shipping" and status in RETURN_STATUS_TEXTS:
        return status, RETURN_STATUS_TEXTS[status]

    now = now or datetime.now()
    eta = parse_datetime(row.get("estimated_arrival"))
    if eta is not None and now >= eta:
        # 换货：寄回件到仓后要等商家重新发货，不能直接算完成
        if rtype == "exchange" and not str(row.get("reship_waybill") or "").strip():
            return "received", RETURN_STATUS_TEXTS["received"]
        return "done", RETURN_STATUS_TEXTS["done"]
    return "shipping", RETURN_STATUS_TEXTS["shipping"]

def get_order_with_logistics(order_id):
    """查询订单及其物流信息；订单不存在返回 None。"""
    ensure_logistics()
    oid = str(order_id or "").strip()
    if not oid:
        return None
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT o.id, o.goodsname, o.product_id, o.quantity, o.price, o.name, o.user_id, o.address, o.waybill, "
                "o.group_id, o.merchant_id, o.merchant_name, o.create_time, "
                "l.shipped_at, l.estimated_arrival, l.delivered_at, l.carrier "
                "FROM `order` o LEFT JOIN `logistics` l ON o.waybill = l.waybill "
                "WHERE o.id=%s",
                (oid,),
            )
            return cur.fetchone()
    finally:
        conn.close()

def actually_received(order):
    """顾客是否【真实签收】（即点过「确认收货」）。

    物流档位 step>=4 只是「预计送达时间已过」自动推算的结果，不能当签收：
    只有确认收货时写入的 delivered_at 才是可信的签收时刻（该字段也只在此处写入）。
    未真实签收的订单一律按「未签收」口径处理——整单退回、原运单号不变、无需寄回。
    """
    if not isinstance(order, dict) or not order:
        return False
    # 已确认收货比自动推算的档位更可信：即使档位还没推进到 4 也算已签收
    return parse_datetime(order.get("delivered_at")) is not None


def check_return_eligibility(order, return_type="return"):
    """
    校验原订单物流状态与时间窗：
        - 未发货（step=0）：退款 / 退货直接受理（无需理由、无需商家同意）；不允许换货
        - 已发货未签收（含自动标为已签收、但顾客未确认收货）：可退/换/退款，
          不受时间窗限制，只能整单退回、原运单号不变、无需寄回
        - 已真实签收：退货 5 分钟内、换货 10 分钟内有效；退款不限时间窗
    返回 (是否可申请, step, text, 提示, received, received_at)
        received: bool 顾客是否【真实签收】；为 False 时一律走整单退回路径
        received_at: datetime 真实签收时间（未真实签收为 None）
    """
    if order is None:
        return False, 0, "不存在", "订单不存在", False, None

    step, text = order_status(order)
    # 时间窗起点只认「实际签收时间」。物流档位是按「预计送达时间」自动推算的，
    # 预计送达只是估算值，不能当签收时刻——否则顾客还没收到货就会被判超时。
    received_at = parse_datetime(order.get("delivered_at"))
    # 自动档位已签收，或顾客已真实确认收货，都进入「签收分支」再按窗口判定
    auto_received = (step >= 4) or (received_at is not None)
    # 对外统一口径：只有真实签收才生成寄回单号、才允许部分数量退换
    received = received_at is not None

    # 未发货：不能申请换货（货还没发出）；退款 / 退货一律直接受理
    if step == 0 and return_type == "exchange":
        return (False, step, text,
                "商品尚未发货，不能申请换货；未发货可直接申请退款或退货",
                received, received_at)

    # 退款不限制物流状态与时间窗
    if return_type == "refund":
        if step == 0:
            return True, step, text, "商品尚未发货，可直接退款（无需理由）", received, received_at
        return True, step, text, "可以申请退款", received, received_at

    if not auto_received:
        if step == 0:
            return True, step, text, "商品尚未发货，可直接退货（无需理由）", received, received_at
        # 已发货未签收：可退可换，不受时间窗限制，但只能全部退回
        return True, step, text, "未签收，可以申请退换货（需全部退回）", received, received_at

    # 已签收：检查时间窗。只有顾客真实签收（delivered_at 有值）才启用窗口。
    # 若只是「预计送达时间已过」自动推进到已签收档位、顾客尚未确认收货，
    # 就没有可信的签收起点，此时不拦超时，避免「还没收到却说已超过 5 分钟」。
    if received_at is None:
        return (True, step, text,
                "商品尚未确认收货，不受退换货时间窗限制，可以申请",
                received, None)

    now = datetime.now()
    elapsed = (now - received_at).total_seconds() / 60.0  # 真实签收后经过的分钟数
    if elapsed < 0:
        elapsed = 0
    window = EXCHANGE_WINDOW_MINUTES if return_type == "exchange" else RETURN_WINDOW_MINUTES
    type_text = TYPE_TEXTS.get(return_type, "退货")
    if elapsed > window:
        return (False, step, text,
                f"{type_text}需在签收后 {window} 分钟内申请；"
                f"实际签收时间 {format_datetime(received_at)}，已过 {elapsed:.1f} 分钟，当前已超过",
                received, received_at)
    return True, step, text, "可以申请", received, received_at


def next_refund_status(current):
    """退款状态机：requested → returning → delivering → received → refunded。"""
    current = str(current or "requested")
    if current in REFUND_FLOW:
        idx = REFUND_FLOW.index(current)
        return REFUND_FLOW[min(idx + 1, len(REFUND_FLOW) - 1)]
    return "returning"

