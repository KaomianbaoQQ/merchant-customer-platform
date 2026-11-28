"""公网发布接口：/api/platform/public

平台管理员在后台就能看到「现在商城对外的地址是什么、隧道有没有在跑」，
并直接开启 / 关闭，不必再回终端敲命令。

    GET  /api/platform/public          当前公网状态
    POST /api/platform/public/start    开启（后台进行，前端轮询状态）
    POST /api/platform/public/stop     关闭

真正的隧道进程由 工具/公网服务.py 负责（守护 + 断线重连），
两边共用项目根目录的「公网状态.json」，所以命令行和后台看到的永远一致。

安全：本接口只对平台管理员开放；公网访问时 后端/public_access.py 会拦掉
整个 /api/platform 前缀，外部拿不到这里的信息。
"""
import json
import os
import subprocess
import sys
import urllib.request

from flask import Blueprint, jsonify, request

from 公共.admin_auth import verify_token

bp = Blueprint("platform_public", __name__, url_prefix="/api/platform/public")

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATE_FILE = os.path.join(ROOT_DIR, "公网状态.json")
SERVICE_SCRIPT = os.path.join(ROOT_DIR, "工具", "公网服务.py")
LOG_FILE = os.path.join(ROOT_DIR, "公网日志.txt")
FUNNEL_HINT = "https://login.tailscale.com/f/funnel"


def _token():
    """令牌只从请求头读取（URL 里的令牌会进浏览器历史与访问日志）。"""
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("X-Platform-Token") or "").strip()


def _require_admin():
    if not verify_token(_token()):
        return jsonify({"ok": False, "error": "请先登录平台管理员账号", "code": "NO_AUTH"}), 401
    return None


def _state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _backend_ok(port):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def _python():
    candidate = os.path.join(ROOT_DIR, ".venv", "bin", "python")
    return candidate if os.path.isfile(candidate) else sys.executable


def _spawn(action):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CODEBUDDY_")}
    for key in ("PYTHONPATH", "PYTHONSTARTUP"):
        env.pop(key, None)
    subprocess.Popen(
        [_python(), SERVICE_SCRIPT, action], cwd=ROOT_DIR, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )


@bp.get("")
def api_public_status():
    err = _require_admin()
    if err:
        return err
    st = _state()
    port = int(st.get("port") or 8000)
    provider = st.get("provider") or ""
    url = st.get("url") or ""
    running = _alive(st.get("daemon_pid"))
    return jsonify({
        "ok": True,
        "url": url,
        "provider": provider,
        "provider_label": {"funnel": "Tailscale Funnel（地址固定）",
                           "quick": "Cloudflare 快速隧道（重启换地址）"}.get(provider, "未开启"),
        "stable": provider == "funnel",
        "running": running,
        "backend": "ok" if _backend_ok(port) else "down",
        "port": port,
        "since": st.get("since") or "",
        "updated_at": st.get("updated_at") or "",
        "error": st.get("error") or "",
        "funnel_hint": FUNNEL_HINT,
        "log_tail": _tail_log(12),
    })


def _tail_log(n):
    """最近日志：跳过 cloudflared 的预检表格与连通性流水，只留人看得懂的几行。"""
    try:
        with open(LOG_FILE, encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()[-400:]
    except OSError:
        return ""
    keep = []
    for line in lines:
        text = line.rstrip("\n")
        if not text.strip():
            continue
        if "precheck" in text or "|" in text or "+---" in text:
            continue
        if "Unable to establish connection" in text or "Retrying connection" in text:
            continue
        keep.append(text)
    return "\n".join(keep[-n:])


@bp.post("/start")
def api_public_start():
    err = _require_admin()
    if err:
        return err
    st = _state()
    if _alive(st.get("daemon_pid")):
        return jsonify({"ok": True, "message": "公网服务已在运行", "url": st.get("url") or ""})
    _spawn("start")
    return jsonify({"ok": True, "message": "正在开启公网通道（约 10–60 秒），可在本页刷新查看"})


@bp.post("/stop")
def api_public_stop():
    err = _require_admin()
    if err:
        return err
    _spawn("stop")
    return jsonify({"ok": True, "message": "已提交关闭"})
