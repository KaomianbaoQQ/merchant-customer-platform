"""IP 查询接口：GET /api/ip[?ip=1.2.3.4]

不传 ip 时查询本机出口公网 IP；传入 ip 时查询该 IP 的归属地。
默认需要登录（顾客 / 管理员）。若要对游客开放，可在 config.json 的
access.public_read_paths 中加入 "/api/ip"。
"""
from flask import Blueprint, jsonify, request

from IP检测 import query_ip

bp = Blueprint("ip", __name__, url_prefix="/api")


@bp.get("/ip")
def api_ip():
    raw = (request.args.get("ip") or "").strip()
    try:
        result = query_ip(raw or None)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify(result), (200 if result.get("ok") else 502)
