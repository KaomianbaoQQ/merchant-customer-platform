"""在线客服（商品咨询）接口。"""
from flask import Blueprint, jsonify, request

from 公共 import store
from 客服.auto_reply_service import handle_chat_message
from ..common import resolve_user

bp = Blueprint("consult", __name__, url_prefix="/api")


@bp.post("/consult")
def api_consult():
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    if not message:
        return jsonify({"ok": False, "error": "请输入咨询内容"}), 400

    # 身份只认令牌，不认请求体里自报的 user
    user = resolve_user(data.get("user"))
    if user is None:
        return jsonify({
            "ok": False, "reply": "", "needs_human": False,
            "error": "请先登录后再咨询",
        }), 401

    product = data.get("product") or {}
    pid = str(product.get("id") or data.get("product_id") or "").strip()
    # 会话归属（商户）由服务端商品数据推导，不信任前端传来的 merchant_id / merchant_name
    goods = store.get_product(pid, include_offline=True) if pid else None
    merchant_id = str((goods or {}).get("owner_id") or "").strip()
    if not goods or not merchant_id:
        return jsonify({
            "ok": False, "reply": "", "needs_human": False,
            "error": "商品不存在或缺少所属商家",
        }), 400
    merchant_name = str(goods.get("owner_name") or "").strip() or "商家"

    result = handle_chat_message(
        message,
        product=goods,
        user=user,
        merchant_id=merchant_id,
        merchant_name=merchant_name,
    )

    return jsonify({
        "ok": result.get("ok"),
        "reply": result.get("bot") or "",
        "needs_human": result.get("needs_human", False),
        "error": result.get("error"),
    })
