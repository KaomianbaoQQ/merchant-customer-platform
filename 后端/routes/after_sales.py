"""售后客服接口（需登录）。"""
from flask import Blueprint, jsonify, request

from 售后.chat import (ensure_chat_table, mark_session_read, new_session_id,
                       save_message, get_recent_messages)
from 售后.service import handle_after_sales
from ..common import resolve_user

bp = Blueprint("after_sales", __name__, url_prefix="/api")

@bp.post("/after-sales")
def api_after_sales():
    data = request.get_json(silent=True) or {}
    user = resolve_user(data.get("user"))
    if user is None:
        return jsonify({"ok": False, "error": "请先登录后再使用售后客服"}), 401

    message = str(data.get("message") or "").strip()
    images = data.get("images") or []
    if not message and not images:
        return jsonify({"ok": False, "error": "请输入内容或上传图片"}), 400

    ensure_chat_table()
    session_id = str(data.get("session_id") or "").strip() or new_session_id(user["id"])
    # 会话号形如「顾客id-时间戳」：不允许借别人的会话号读写他人记录（管理员放行）
    if not _session_owned(session_id, user):
        return jsonify({"ok": False, "error": "无权访问他人的售后会话"}), 403
    save_message(session_id, user["id"], user["name"], "user", message, images=images)

    result = handle_after_sales(user, message, session_id=session_id)
    # 顾客就在售后面板里：客服刚给的那条回复直接算「已读」
    mark_session_read(session_id)
    result["session_id"] = session_id
    return jsonify(result)

@bp.get("/after-sales")
def api_after_sales_history():
    """恢复售后客服历史消息（刷新后调用）。"""
    user = resolve_user(data_from_query(request.args))
    if user is None:
        return jsonify({"ok": False, "error": "请先登录"}), 401

    ensure_chat_table()
    session_id = str(request.args.get("session_id") or "").strip()
    if not session_id:
        return jsonify({"ok": True, "messages": [], "session_id": None})
    # 会话号可被枚举：必须以「顾客id-」开头，否则拒绝（管理员放行）
    if not _session_owned(session_id, user):
        return jsonify({"ok": False, "error": "无权访问他人的售后会话"}), 403

    mark_session_read(session_id)
    rows = get_recent_messages(session_id, limit=50)
    messages = []
    for r in rows:
        role = r.get("role") or "user"
        messages.append({
            "id": f"{session_id}-{len(messages)}",
            "role": "user" if role == "user" else "bot",
            "text": r.get("content") or "",
            "images": [str(x) for x in (r.get("images") or []) if str(x or "").strip()],
            "read_user": bool(r.get("read_user", role != "user")),
            "read_agent": bool(r.get("read_agent", role != "user")),
        })
    return jsonify({"ok": True, "messages": messages, "session_id": session_id})

def data_from_query(args):
    """把 query string 转成 resolve_user 需要的 dict。"""
    return {
        "id": args.get("user_id"),
        "name": args.get("user_name"),
    }

def _session_owned(session_id, user):
    """售后会话归属校验：会话号必须以「顾客 id-」开头，管理员放行。"""
    if user.get("is_admin"):
        return True
    return str(session_id).startswith(f"{user['id']}-")
