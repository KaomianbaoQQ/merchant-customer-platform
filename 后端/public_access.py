"""公网访问限制：外网只能打开「顾客商城」，商户后台 / 平台管理仅限本机。

背景：`工具/公网访问.command` 用 Cloudflare 快速隧道，只把本机 8000 端口发布到公网，
Dify（80）、MySQL（3306）等本地服务不对外暴露。

隧道请求由本机 cloudflared 转发进来，Flask 看到的 remote_addr 一律是 127.0.0.1，
所以这里同时看代理头（Cf-Connecting-Ip 等）来判断请求是否来自公网。

可信来源判定：只信 Cloudflare 边缘会覆写的 `Cf-Connecting-Ip`。
`X-Real-Ip` / `X-Forwarded-For` 客户端可以随意伪造，默认不参与身份判定
（限流键用它等于让攻击者每次换一个 IP）。若确实前置了会覆写 XFF 的自建
反向代理，可在 config.json 里设 `access.trust_forwarded_for = true` 打开。
"""
import os

from flask import request

LOOPBACK = {"127.0.0.1", "::1", "localhost", ""}

# 隧道 / 代理注入的头：出现即说明请求来自公网（本机浏览器不会带这些头）
PROXY_HEADERS = ("Cf-Connecting-Ip", "X-Real-Ip", "X-Forwarded-For", "Cf-Ray")

# 公网允许访问的路径：顾客商城页面 + 商品图片 + 顾客侧接口
PUBLIC_PATHS = (
    "/",
    "/i18n",
    "/images",
    "/api/health",
    "/api/login",
    "/api/logout",
    "/api/register",
    "/api/change-password",
    "/api/reset-password",
    "/api/forgot-account",
    "/api/bind-email",
    "/api/email",
    "/api/cart",
    "/api/products",
    "/api/behavior",
    "/api/regions",
    "/api/orders",
    "/api/addresses",
    "/api/returns",
    "/api/chat",
    "/api/consult",
    "/api/after-sales",
    "/api/logistics",
    "/api/upload",
    "/api/v2",
    "/load",
)

# 公网禁止访问的路径：商户后台、平台管理、统一入口导航
PRIVATE_PATHS = ("/merchant", "/platform", "/entry", "/api/merchant", "/api/platform")


def _trust_forwarded_for():
    """是否信任 X-Real-Ip / X-Forwarded-For（默认关闭）。"""
    env = str(os.environ.get("KB_TRUST_XFF") or "").strip().lower()
    if env:
        return env not in ("false", "0", "no", "off")
    try:
        from 公共 import app_config
        val = app_config.get("access.trust_forwarded_for", False)
        if isinstance(val, str):
            return val.strip().lower() not in ("false", "0", "no", "off", "")
        return bool(val)
    except Exception:
        return False


def client_ip():
    """真实来访 IP：优先 Cloudflare 边缘头，其次 remote_addr。

    注意：只有 `Cf-Connecting-Ip` 是可信的（Cloudflare 会覆写客户端自带的同名头）。
    其余代理头默认忽略，避免「改个请求头就绕过限流/风控」。
    """
    cf = (request.headers.get("Cf-Connecting-Ip") or "").strip()
    if cf:
        return cf
    if _trust_forwarded_for():
        for header in ("X-Real-Ip", "X-Forwarded-For"):
            value = request.headers.get(header)
            if value:
                return value.split(",")[0].strip()
    return request.remote_addr or ""


def _trust_local_network():
    """是否把「没有代理头」的请求一律视为本机（容器部署时需要）。

    容器里 app 只把 8000 绑到宿主机 127.0.0.1，宿主机浏览器与 cloudflared 都从
    docker 网关（172.x）进来，remote_addr 不再是 127.0.0.1。此时：
      · 带 Cf-Ray / Cf-Connecting-Ip  → 走隧道，是公网
      · 什么都不带                    → 只能是宿主机本机（局域网连不到这个端口）
    因此打开此开关后，「无代理头 = 本机」。
    """
    env = str(os.environ.get("KB_TRUST_LOCAL_NETWORK") or "").strip().lower()
    if env:
        return env not in ("false", "0", "no", "off")
    try:
        from 公共 import app_config
        val = app_config.get("access.trust_local_network", False)
        if isinstance(val, str):
            return val.strip().lower() not in ("false", "0", "no", "off", "")
        return bool(val)
    except Exception:
        return False


def is_external():
    """请求是否来自本机以外（公网隧道 / 局域网其它设备）。"""
    if any(request.headers.get(h) for h in PROXY_HEADERS):
        return True
    if _trust_local_network():
        return False
    return client_ip() not in LOOPBACK


def allow_public(path):
    """公网请求只放行顾客商城的页面与接口。"""
    if any(path.startswith(p) for p in PRIVATE_PATHS):
        return False
    if path == "/":
        return True
    return any(path.startswith(p) for p in PUBLIC_PATHS)


def guard():
    """before_request 钩子：拦住外部对商户 / 平台相关地址的访问。"""
    if request.method == "OPTIONS" or not is_external():
        return None
    if allow_public(request.path):
        return None
    if request.path.startswith("/api/"):
        return {"ok": False, "error": "该接口仅限本机访问"}, 403
    return (
        "<meta charset='utf-8'><h3>商户后台 / 平台管理仅限本机访问</h3>"
        "<p>公网只开放顾客商城，请访问 <a href='/'>商城首页</a>。</p>",
        403,
        {"Content-Type": "text/html; charset=utf-8"},
    )