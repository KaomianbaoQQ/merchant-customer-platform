"""测试商城后端应用：Flask 工厂 + 启动。

    create_app()   创建 Flask 应用并注册蓝图 / CORS / 全站准入控制
    bootstrap()    启动前自检并建表（含 cs.audit_log 操作留痕表）
    run_server()   启动 HTTP 服务 + 库存预占超时清理线程
"""
import os

from flask import Flask, jsonify, request

from 售后.order import ensure_tables
from 售后.address import ensure_address_table
from 售后.chat import ensure_chat_table
from 售后.returns import ensure_return_table
from 售后.review import ensure_tables as ensure_review_tables
from 物流.repository import ensure_logistics
from 公共.accounts import ensure_merchant_table
from 公共.behavior import ensure_indexes as ensure_behavior_indexes
from 公共 import inventory, stock_cache, async_orders
from .routes import register_routes
from .public_access import guard
from . import access_control

# 单次请求体上限（图片上传单张 8MB，留出多图与表单开销的余量）。
# 不设置时 Flask 会把任意大小的请求体读进内存，一个 2GB 上传就能把进程打满。
MAX_CONTENT_LENGTH = 32 * 1024 * 1024


# 安全响应头：三端页面与接口共用
# CSP 目前必须放行 'unsafe-inline'：三个前端都是单文件 HTML，内联 <script> 与
# onclick 属性大量存在。它的价值在于限制外部脚本/外连域名，不能替代输出转义；
# 后续把内联事件改成事件委托后，再去掉 unsafe-inline 并加 nonce。
CSP = (
    "default-src 'self'; "
    "base-uri 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "img-src 'self' data: blob: https:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "font-src 'self' data:; "
    "form-action 'self'"
)


def _cors_allowed_origins():
    """额外放行的跨域来源（同源永远放行）。

    需要外部页面调接口时在 .env 里配 KB_CORS_ORIGINS=http://a,http://b，
    默认空集合 —— 不给 ACAO 头，也就是不允许跨域。
    """
    raw = os.environ.get("KB_CORS_ORIGINS", "")
    return {item.strip().rstrip("/") for item in raw.split(",") if item.strip()}


def security_headers(resp):
    """统一响应头：安全头 + 收紧后的 CORS。

    以前是 Access-Control-Allow-Origin: *，等于任何站点都能带着用户凭据
    读接口；现在只在同源或白名单下回显 Origin。
    """
    origin = request.headers.get("Origin")
    if origin and (origin.rstrip("/") == request.host_url.rstrip("/")
                   or origin.rstrip("/") in _cors_allowed_origins()):
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"

    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
    )
    resp.headers["Content-Security-Policy"] = CSP
    # 只对 HTTPS 有意义；浏览器在 http 下会忽略 HSTS，本地调试不受影响
    resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp


def create_app():
    """创建并配置 Flask 应用。"""
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH
    app.after_request(security_headers)
    app.before_request(guard)
    # 统一入口：强制登录 / 角色权限 / 次数限制 / 操作留痕
    # 放在 guard 之后；被公网白名单拦下的请求同样会被 after 钩子留痕
    app.before_request(access_control.before)
    app.after_request(access_control.after)

    @app.errorhandler(413)
    def too_large(_exc):
        return jsonify({"ok": False, "error": "请求体过大（上限 32MB）"}), 413

    register_routes(app)
    return app


def bootstrap():
    """启动前确保相关表 / 字段存在。"""
    ensure_tables()
    ensure_logistics()
    ensure_chat_table()
    ensure_return_table()
    ensure_address_table()
    ensure_merchant_table()
    ensure_review_tables()
    ensure_behavior_indexes()
    inventory.ensure_tables()
    inventory.sync_all_products()
    access_control.ensure_audit_table()
    # 异步主链路：库存缓存的一次性种子 + 过期预占清理 + 后台落库线程。
    # 都放在 bootstrap 里，本地 main.py 与容器 wsgi.py 两条入口都能生效。
    if async_orders.settings()["enabled"]:
        stock_cache.ensure_seeded()
        stock_cache.start_cleanup_worker()
        async_orders.start_worker()


def run_server(host="0.0.0.0", port=8000):
    """启动 HTTP 服务。"""
    bootstrap()
    # 过期未支付的预占需要定时释放，否则库存会被永久锁住
    inventory.start_cleanup_worker()
    app = create_app()
    print(f"测试商城后端启动：http://127.0.0.1:{port}")
    app.run(host=host, port=port, debug=False, threaded=True)
