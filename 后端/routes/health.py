"""健康检查：轻量探活（MySQL / Redis / MongoDB），不在请求链路中执行建表 DDL。"""
import threading
import time

from flask import Blueprint, jsonify

from 公共.db_config import get_conn, MONGO_CONFIG
from 公共 import async_orders, stock_cache

bp = Blueprint("health", __name__, url_prefix="/api")

_CACHE_TTL = 2.0
_CACHE_LOCK = threading.Lock()
_CACHE_AT = 0.0
_CACHE_BODY = None
_CACHE_CODE = 200


def _check_mysql():
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        return True, "ok"
    except Exception as exc:
        return False, str(exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _check_redis():
    if not async_orders.settings()["enabled"]:
        return True, "disabled"
    try:
        stock_cache.get_redis().ping()
        return True, "ok"
    except Exception as exc:
        return False, str(exc)


def _check_mongo():
    uri = str((MONGO_CONFIG or {}).get("uri") or "").strip()
    if not uri:
        return True, "disabled"
    client = None
    try:
        from pymongo import MongoClient
        client = MongoClient(uri, serverSelectionTimeoutMS=1500, connectTimeoutMS=1500)
        client.admin.command("ping")
        return True, "ok"
    except Exception as exc:
        return False, str(exc)
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


@bp.get("/health")
def api_health():
    global _CACHE_AT, _CACHE_BODY, _CACHE_CODE
    now = time.time()
    with _CACHE_LOCK:
        if _CACHE_BODY is not None and (now - _CACHE_AT) < _CACHE_TTL:
            return jsonify(_CACHE_BODY), _CACHE_CODE

    ok_mysql, msg_mysql = _check_mysql()
    ok_redis, msg_redis = _check_redis()
    ok_mongo, msg_mongo = _check_mongo()

    # MySQL 是核心依赖；MongoDB / Redis 异常时降级展示状态但不阻断主链路探活
    ok = ok_mysql
    body = {
        "ok": ok,
        "mysql": msg_mysql,
        "redis": msg_redis,
        "mongo": msg_mongo,
    }
    code = 200 if ok else 503
    with _CACHE_LOCK:
        _CACHE_AT = time.time()
        _CACHE_BODY = body
        _CACHE_CODE = code
    return jsonify(body), code
