"""顾客 ↔ 商家沟通接口（客户前端）。

顾客在「联系商家」里发送消息，先由 Dify 知识库自动回答（bot 消息），
不再依赖商家实时回复；当顾客累计说出「人工」满 3 次后，会话标记为
needs_human，商家在商户后台看到高亮 + 完整对话记录并可真人回复。
会话按「商户 + 顾客」隔离：顾客在某个商品页咨询时，merchant_id 即为
该商品所属商家。
"""
from flask import Blueprint, jsonify, request

from 公共 import store
from 客服.auto_reply_service import handle_chat_message
from ..common import resolve_user

bp = Blueprint("merchant_chat", __name__, url_prefix="/api")

def _identity(raw):
    """解析会话身份：一律以 resolve_user（令牌）为准。

    未登录只当游客：编号必须带 guest 前缀（否则统一归为 guest），
    显示名固定为「游客」，不接受前端传来的 name 冒充他人。
    """
    user = resolve_user(raw)
    if user is not None:
        return user
    gid = str((raw or {}).get("id") or "").strip() if isinstance(raw, dict) else ""
    if not gid.startswith("guest"):
        gid = "guest"
    return {"id": gid, "name": "游客"}

@bp.post("/chat")
def api_send():
    data = request.get_json(silent=True) or {}
    text = str(data.get("message") or "").strip()
    images = data.get("images") or []
    if not text and not images:
        return jsonify({"ok": False, "error": "请输入消息内容或上传图片"}), 400
    merchant_id = str(data.get("merchant_id") or "platform").strip() or "platform"
    merchant_name = str(data.get("merchant_name") or "").strip()
    user = _identity(data.get("user"))
    result = handle_chat_message(
        text,
        product=data.get("product"),
        user=user,
        merchant_id=merchant_id,
        merchant_name=merchant_name,
        images=images,
    )
    if not result.get("ok"):
        return jsonify(result), 400
    # 顾客此刻就在客服面板里：刚生成的机器人 / 商家消息直接算「已读」
    store.mark_read(merchant_id, str(user["id"]), "user")
    return jsonify(result)

@bp.get("/chat")
def api_poll():
    merchant_id = str(request.args.get("merchant_id") or "platform").strip() or "platform"
    arg_uid = str(request.args.get("user_id") or "").strip()
    user = _identity({"id": arg_uid})
    # 会话归属只认身份：只有管理员才允许用 query 里的 user_id 看别人的会话
    user_id = user["id"]
    if user.get("is_admin") and arg_uid:
        user_id = arg_uid
    store.mark_read(merchant_id, user_id, "user")
    thread = store.get_thread(merchant_id, user_id)
    return jsonify({
        "ok": True,
        "messages": thread.get("messages") or [],
        "user_name": thread.get("user_name") or "",
        "needs_human": bool(thread.get("needs_human")),
        # 商家真人已回复过：会话保持人工通道（前端据此不再重复提示「已转人工」）
        "human_handled": bool(thread.get("human_handled")),
    })
