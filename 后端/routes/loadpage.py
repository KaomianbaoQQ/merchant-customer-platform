"""压测页托管：/load/*

页面文件在项目根目录的「伙伴压测包」里，由 工具/秒杀压测.py export --web 生成。

为什么挂在平台自己身上、而不是单独起一个服务：
    压测页必须和下单接口同源（同一个域名），浏览器跨域时读不到状态码，
    压测就统计不出「平台接下了多少单」。挂在 Flask 上天然同源，一条隧道就够。

访问控制：链接里带 share.json 中随机生成的 k，没有 k 一律 404。
这些文件只含脱敏的下单模板与测试顾客令牌，不含任何用户隐私。
"""
import json
import os

from flask import Blueprint, abort, request, send_from_directory

bp = Blueprint("loadpage", __name__)

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOAD_DIR = os.path.join(ROOT_DIR, "伙伴压测包")


def _access_key():
    try:
        with open(os.path.join(LOAD_DIR, "share.json"), encoding="utf-8") as f:
            return str((json.load(f) or {}).get("access_key") or "")
    except (OSError, ValueError):
        return ""


@bp.get("/load/<path:name>")
def load_file(name):
    key = _access_key()
    if not key or request.args.get("k") != key:
        abort(404)
    if ".." in name or name.startswith("/"):
        abort(404)
    return send_from_directory(LOAD_DIR, name)
