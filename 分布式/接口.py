"""异步下单接口：接收请求 -> Redis 原子预占 -> Kafka 入队 -> 立即返回。

这是 POC 的写入入口。同步版 /api/orders 保持不变，两条链路互不干扰。
"""
import re
import uuid

from flask import Blueprint, g, jsonify, request

from 公共.regions import validate_region
from . import 库存, 目录, 状态, 消息
from .配置 import settings

bp = Blueprint("distributed_orders", __name__, url_prefix="/api/v2")

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _request_id():
    rid = (request.headers.get("X-Request-Id")
           or (request.get_json(silent=True) or {}).get("request_id")
           or uuid.uuid4().hex)
    rid = str(rid).strip()
    if not _REQUEST_ID_RE.match(rid):
        return None
    return rid


@bp.post("/orders/async")
def api_async_order():
    cfg = settings()
    if not cfg["enabled"]:
        return jsonify({"ok": False, "error": "分布式订单 POC 未启用"}), 503

    data = request.get_json(silent=True) or {}
    # 复用准入钩子已解析的身份，避免每单再查一次 MySQL 用户表。
    identity = getattr(g, "access_identity", None)
    if identity is None or identity.get("role") != "customer":
        return jsonify({"ok": False, "error": "请先登录后再结算"}), 401
    user = {
        "id": str(identity["id"]),
        "name": str(identity.get("name") or ""),
        "role": "user",
        "is_admin": False,
    }

    rid = _request_id()
    if rid is None:
        return jsonify({"ok": False, "error": "request_id 只能是 1-64 位字母、数字、下划线或连字符"}), 400

    # 幂等：同一 request_id 重复提交直接返回已有状态，不会重复预占库存
    if 状态.exists(rid):
        return jsonify({"ok": True, "duplicate": True, **(状态.get_status(rid) or {})}), 202

    province = str(data.get("province") or "").strip()
    city = str(data.get("city") or "").strip()
    district = str(data.get("district") or "").strip()
    detail = str(data.get("detail") or "").strip()
    ok_region, region_msg = validate_region(province, city, district)
    if not ok_region:
        return jsonify({"ok": False, "error": region_msg}), 400
    if not detail:
        return jsonify({"ok": False, "error": "请填写详细地址"}), 400
    address = f"{province}{city}{district}{detail}"

    receiver_name = str(data.get("receiver_name") or "").strip() or str(user.get("name") or "")
    phone = str(data.get("phone") or "").strip()
    if not phone or not re.match(r"^[0-9\-+\s]{6,20}$", phone):
        return jsonify({"ok": False, "error": "请填写有效的联系电话"}), 400

    items = [it for it in (data.get("items") or []) if isinstance(it, dict)]
    if not items:
        return jsonify({"ok": False, "error": "购物袋为空"}), 400

    offline = 目录.offline_ids()
    blocked = [str(it.get("product_id") or "") for it in items
               if str(it.get("product_id") or "") in offline]
    if blocked:
        return jsonify({"ok": False, "error": "商品已下架，请刷新页面", "offline": blocked}), 409

    ok, msg, lines = 目录.normalize(items)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400

    ok, msg = 库存.reserve(rid, lines)
    if not ok:
        状态.set_status(rid, "failed", error=msg, user_id=user["id"])
        return jsonify({"ok": False, "error": msg, "request_id": rid}), 409

    状态.set_status(rid, "queued", user_id=user["id"], item_count=len(lines))

    payload = {
        "request_id": rid,
        "user": {"id": str(user["id"]), "name": str(user.get("name") or ""), "role": "user"},
        "items": items,
        "lines": lines,
        "address": address,
        "phone": phone,
        "receiver_name": receiver_name,
    }
    ok, msg = 消息.enqueue(payload)
    if not ok:
        库存.release(rid)
        状态.set_status(rid, "failed", error=msg, user_id=user["id"])
        return jsonify({"ok": False, "error": msg, "request_id": rid}), 503

    return jsonify({
        "ok": True,
        "request_id": rid,
        "status": "queued",
        "poll_url": f"/api/v2/orders/async/{rid}",
    }), 202


@bp.get("/orders/async/<request_id>")
def api_async_order_status(request_id):
    """查询异步下单结果。"""
    state = 状态.get_status(request_id)
    if state is None:
        return jsonify({"ok": False, "error": "request_id 不存在或已过期"}), 404
    return jsonify({"ok": True, **state})
