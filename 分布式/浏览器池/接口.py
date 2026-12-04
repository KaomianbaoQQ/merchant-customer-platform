"""浏览器池的 HTTP 接口（给网关调用，不是给浏览器直接调用）。

    POST /api/v2/browser/pull      网关代某台机器来领任务
    POST /api/v2/browser/result    网关交回一份副本结果
    GET  /api/v2/browser/stats     队列与进度
    GET  /api/v2/browser/cache     预计算结果（平台分析页对照用）
    POST /api/v2/browser/seed      手动生成一批 K1 任务（调试用）
    GET  /api/v2/browser/key       公钥（浏览器可用来离线验签）

鉴权用共享令牌 X-Pool-Token，和浏览器无关：浏览器只跟网关说话，
真正能改队列的只有网关和本机脚本。
"""
import hmac
import json
import time

from flask import Blueprint, jsonify, request

from . import 协议, 调度
from .配置 import settings

bp = Blueprint("browser_pool", __name__, url_prefix="/api/v2/browser")


def _authorized():
    want = str(settings().get("token") or "")
    got = str(request.headers.get("X-Pool-Token") or "")
    return bool(want) and hmac.compare_digest(want, got)


def _deny():
    return jsonify({"ok": False, "error": "令牌不正确"}), 401


@bp.post("/pull")
def api_pull():
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or {}
    try:
        tasks = 调度.pull(data.get("worker_id"), slots=data.get("slots") or 1)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "tasks": []}), 503
    return jsonify({"ok": True, "tasks": tasks})


@bp.post("/result")
def api_result():
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or {}
    try:
        verdict = 调度.submit(
            data.get("task_id"),
            data.get("replica") or 0,
            data.get("worker_id") or "",
            data.get("output"),
            elapsed_ms=data.get("elapsed_ms") or 0,
        )
    except Exception as exc:
        return jsonify({"ok": False, "state": "rejected", "error": str(exc)}), 503
    return jsonify(verdict)


@bp.get("/stats")
def api_stats():
    if not _authorized():
        return _deny()
    return jsonify(调度.stats())


@bp.get("/cache")
def api_cache():
    if not _authorized():
        return _deny()
    return jsonify({"ok": True, "data": 调度.cache_read()})


@bp.get("/key")
def api_key():
    """公钥不含私钥信息，无需鉴权。"""
    return jsonify({"ok": True, "key": 协议.public_key()})


@bp.post("/seed")
def api_seed():
    """生成一批 K1 任务（分片）并入队。默认按配置的分片大小全量生成。"""
    if not _authorized():
        return _deny()
    from .常驻 import build_k1

    data = request.get_json(silent=True) or {}
    try:
        ok, msg, count = build_k1(
            shard_users=int(data.get("shard_users") or settings()["shard_users"]),
            top_k=int(data.get("top_k") or settings()["top_k"]),
            limit_users=int(data.get("limit_users") or 0),
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify({"ok": ok, "message": msg, "replicas": count, "at": int(time.time())})
