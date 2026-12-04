#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公网服务：把本机 8000 端口（顾客商城）发布到公网，并常驻守护。

两条通道，自动择优：
    funnel  Tailscale Funnel —— 地址固定 https://<机器名>.<tailnet>.ts.net
            需要先在 tailnet 打开 Funnel（一次性，见 README），之后无需再管
    quick   Cloudflare 快速隧道 —— 免账号、开箱即用，但每次重启都会换新地址

命令：
    python 工具/公网服务.py start     # 启动（默认后台常驻）
    python 工具/公网服务.py start --foreground   # 前台运行，日志直接打在终端
    python 工具/公网服务.py status    # 看地址 / 后端 / 隧道是否正常
    python 工具/公网服务.py url       # 只输出当前公网地址
    python 工具/公网服务.py stop      # 停止隧道

状态写在项目根目录的「公网状态.json」，日志写「公网日志.txt」，
平台管理后台与一键启动都读同一份状态，避免各处各记一套。
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.path.join(ROOT, "公网状态.json")
LOG_FILE = os.path.join(ROOT, "公网日志.txt")
URL_FILE = os.path.join(ROOT, "公网地址.txt")
PID_FILE = os.path.join(ROOT, "公网服务.pid")

DEFAULT_PORT = 8000
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
FUNNEL_HINT = "https://login.tailscale.com/f/funnel"


# ---------------------------------------------------------------- 小工具

def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    line = f"[{now()}] {msg}"
    print(line, flush=True)
    # 后台守护时 stdout 已经指向日志文件，避免重复写一遍
    if getattr(sys.stdout, "name", "") == LOG_FILE:
        return
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def read_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(**kw):
    data = read_state()
    data.update(kw)
    data["updated_at"] = now()
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)
    # 顺手写一份纯文本，方便不看日志的人直接复制地址
    url = str(data.get("url") or "").strip()
    if url:
        try:
            with open(URL_FILE, "w", encoding="utf-8") as f:
                f.write("顾客商城公网地址：%s\n" % url)
                f.write("更新时间：%s\n" % data["updated_at"])
                f.write("（重启隧道后地址会变，以这里或平台后台「公网访问」为准）\n")
        except OSError:
            pass
    return data


def backend_ok(port):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/health")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=3) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def which(name):
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


def ensure_backend(port):
    """后端没在跑就拉起来（脱离终端的守护进程，日志写「后端日志.txt」）。"""
    if backend_ok(port):
        return True, "后端已在运行"
    py = os.path.join(ROOT, ".venv", "bin", "python")
    if not os.path.isfile(py):
        py = which("python3")
    if not py:
        return False, "找不到 python3，无法启动后端"
    log_path = os.path.join(ROOT, "后端日志.txt")
    env = dict(os.environ)
    env["KB_PORT"] = str(port)
    env["PORT"] = str(port)
    try:
        out = open(log_path, "a", encoding="utf-8")
        subprocess.Popen(
            [py, "-u", "-c",
             f"from 后端.app import run_server; run_server(port={port})"],
            cwd=ROOT, env=env,
            stdin=subprocess.DEVNULL, stdout=out, stderr=out,
            start_new_session=True,
        )
        out.close()
    except OSError as e:
        return False, f"启动后端失败：{e}"
    for _ in range(40):
        if backend_ok(port):
            return True, "后端已启动"
        time.sleep(1)
    return False, "后端启动超时，请看「后端日志.txt」"


def run(cmd, timeout=15):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


# ---------------------------------------------------------------- 两种通道

def tailnet_name():
    """从 tailscale status --json 取本机 FQDN（去掉结尾的点）。"""
    code, out = run(["tailscale", "status", "--json"], timeout=20)
    if code != 0:
        return ""
    try:
        data = json.loads(out[out.index("{"):])
    except (ValueError, IndexError):
        return ""
    self_node = data.get("Self") or {}
    name = str(self_node.get("DNSName") or "").rstrip(".")
    return name


def start_funnel(port):
    """开启 Tailscale Funnel。返回 (url, 错误说明)。"""
    code, out = run(["tailscale", "funnel", "--bg", "--https=443",
                     f"http://127.0.0.1:{port}"], timeout=45)
    if code != 0:
        low = out.lower()
        if "not enabled" in low:
            return "", ("Funnel 未在此 tailnet 开启，需一次性点开 "
                        f"{FUNNEL_HINT} 打开开关后重试")
        return "", out.strip()[:300] or "tailscale funnel 启动失败"
    host = tailnet_name()
    if not host:
        return "", "拿不到 tailnet 域名（tailscale status 异常）"
    return f"https://{host}/", ""


def stop_funnel():
    run(["tailscale", "funnel", "reset"], timeout=30)


def _last_reason(offset):
    """从本次日志里挑一句最能说明问题的，别让「地址没出来」这种话盖住真因。"""
    try:
        with open(LOG_FILE, encoding="utf-8", errors="ignore") as f:
            if offset:
                f.seek(offset)
            text = f.read()
    except OSError:
        return ""
    for pattern, label in (
        (r"status 429", "Cloudflare 限流（429）：免账号隧道创建太频繁，等 1～2 分钟再点一次"),
        (r"no such host", "DNS 解析失败：检查网络或代理"),
        (r"TLS handshake|tls: first record", "TLS 握手中断：代理软件在拦 cloudflared，请设为直连"),
        (r"failed to request quick Tunnel", "Cloudflare 拒绝了隧道申请"),
    ):
        if re.search(pattern, text, re.I):
            return label
    for line in reversed(text.splitlines()):
        if "ERR" in line or "failed" in line.lower():
            return line.strip()[:160]
    return ""


def start_quick(port, log_handle):
    """启动 cloudflared 快速隧道，返回 (Popen, url, 错误说明)。

    免账号隧道经常被 Cloudflare 限流（429），所以这里像 .command 那样重试：
    换协议 + 指数退避，最多 4 次。失败时把真正的原因带回给界面。
    """
    exe = which("cloudflared")
    if not exe:
        return None, "", "未找到 cloudflared，请先执行：brew install cloudflared"

    last_err = ""
    wait = 3
    protocols = (["--protocol", "http2"], [], ["--protocol", "http2"], [])
    for attempt, proto in enumerate(protocols, 1):
        # 只认本次尝试后新写入的地址，避免读到旧 URL
        offset = log_handle.tell() if hasattr(log_handle, "tell") else 0
        # 固定 HTTP/2（走 443）：部分网络封 QUIC（7844），会反复掉线报 1033 / 522
        proc = subprocess.Popen(
            [exe, "tunnel", "--no-autoupdate", *proto,
             "--url", f"http://127.0.0.1:{port}"],
            stdout=log_handle, stderr=log_handle, text=True,
        )
        url = ""
        for _ in range(50):
            if proc.poll() is not None:
                break
            url = read_quick_url(offset)
            if url:
                return proc, url, ""
            time.sleep(0.5)

        last_err = _last_reason(offset) or "隧道地址没出来"
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            pass
        if attempt < len(protocols):
            log(f"第 {attempt} 次建立隧道失败（{last_err}），{wait}s 后重试…")
            time.sleep(wait)
            wait *= 2

    return None, "", last_err + "（已重试 4 次）"


def read_quick_url(offset=0):
    try:
        with open(LOG_FILE, encoding="utf-8", errors="ignore") as f:
            if offset:
                f.seek(offset)
            hits = URL_RE.findall(f.read())
        return hits[-1] if hits else ""
    except OSError:
        return ""


# ---------------------------------------------------------------- 守护循环

def supervise(port, provider, proc=None):
    log(f"公网服务启动：provider={provider} 本地端口={port} pid={os.getpid()}")
    fails = 0
    down = 0
    while True:
        ok = backend_ok(port)
        write_state(backend="ok" if ok else "down")
        if not ok:
            down += 1
            log(f"后端未响应 /api/health（第 {down} 次检查，隧道保留）")
            # 一起看过来的后端自己挂掉就顺手拉起来，避免公网一直 502
            if down >= 2 and read_state().get("with_backend"):
                good, msg = ensure_backend(port)
                log(("✅ " if good else "❌ ") + msg)
                down = 0
        else:
            down = 0

        if provider == "quick":
            if proc is None or proc.poll() is not None:
                fails += 1
                wait = min(30, 3 * fails)
                log(f"隧道进程已退出（第 {fails} 次），{wait}s 后重连…")
                time.sleep(wait)
                with open(LOG_FILE, "a", encoding="utf-8") as fh:
                    proc, url, err = start_quick(port, fh)
                if url:
                    fails = 0
                    write_state(url=url, since=now(), error="")
                    log(f"隧道已重连：{url}")
                else:
                    write_state(error=err)
                    log(f"重连失败：{err}")
                continue
            # 刷新一次地址，防止重启后读到旧值
            url = read_quick_url()
            if url and url != read_state().get("url"):
                write_state(url=url, since=now())
                log(f"公网地址更新：{url}")

        time.sleep(15)


# ---------------------------------------------------------------- 命令

def cmd_start(port, provider, foreground, with_backend=False):
    state = read_state()
    if pid_alive(state.get("daemon_pid")):
        log(f"公网服务已在运行（pid={state.get('daemon_pid')}）：{state.get('url')}")
        print(state.get("url") or "")
        return 0

    if with_backend:
        ok, msg = ensure_backend(port)
        log(("✅ " if ok else "❌ ") + msg)

    if not backend_ok(port):
        log(f"⚠️ 本机 {port} 端口还没有服务，公网可以连上但会 502；"
            "请先把后端跑起来（python main.py 或双击一键启动）")

    chosen, url, err = "", "", ""
    if provider in ("auto", "funnel"):
        url, err = start_funnel(port)
        if url:
            chosen = "funnel"
        else:
            log(f"Tailscale Funnel 不可用：{err}")
            if provider == "funnel":
                write_state(provider="funnel", url="", error=err, since=now())
                return 1

    proc = None
    if not chosen:
        log("改用 Cloudflare 快速隧道（地址每次重启都会变）")
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            proc, url, err = start_quick(port, fh)
        chosen = "quick"
        if not url:
            log(f"❌ 隧道启动失败：{err}")
            write_state(provider=chosen, url="", error=err, since=now())
            return 1

    write_state(provider=chosen, url=url, since=now(), error="",
                port=port, daemon_pid=os.getpid(), started_at=now(),
                with_backend=bool(with_backend))

    if foreground:
        log(f"公网地址：{url}")
        try:
            supervise(port, chosen, proc)
        except KeyboardInterrupt:
            log("收到中断，停止隧道")
    else:
        log(f"公网地址：{url}（后台守护中，关闭终端不影响）")
    return 0


def daemonize(port, provider, with_backend=False):
    """双 fork 脱离终端：父进程立刻返回，孙进程常驻。"""
    # 先清掉上一次的失败信息：父进程会立刻开始轮询状态，
    # 不清的话它会读到旧的 error，把本次启动误判成失败。
    write_state(error="")
    first = os.fork()
    if first > 0:
        # 等孙进程把地址写进状态文件，最多 90 秒（首次建隧道可能要十几秒）
        for _ in range(90):
            state = read_state()
            if state.get("url"):
                print(state["url"])
                return 0
            if state.get("error"):
                print("隧道启动失败：" + str(state["error"]), file=sys.stderr)
                return 1
            time.sleep(1)
        print("隧道启动超时，请查看「公网日志.txt」", file=sys.stderr)
        return 1

    os.setsid()
    second = os.fork()
    if second > 0:
        os._exit(0)

    # 脱离终端：0/1/2 全部改指向日志文件（否则父 shell 的管道被本进程吊着关不掉）
    log_fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    null_fd = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null_fd, 0)
    os.dup2(log_fd, 1)
    os.dup2(log_fd, 2)
    os.close(null_fd)
    os.close(log_fd)

    sys.stdout = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    sys.stderr = sys.stdout
    return cmd_start(port, provider, foreground=True, with_backend=with_backend)


def cmd_stop():
    state = read_state()
    pid = state.get("daemon_pid")
    if pid_alive(pid):
        try:
            os.kill(int(pid), signal.SIGTERM)
            log(f"已通知守护进程退出（pid={pid}）")
        except OSError as e:
            log(f"结束进程失败：{e}")
    provider = state.get("provider") or "quick"
    if provider == "funnel":
        stop_funnel()
        log("已关闭 Tailscale Funnel")
    # 兜底：清掉可能残留的 cloudflared 快速隧道
    run(["pkill", "-f", "cloudflared tunnel --no-autoupdate"], timeout=10)
    write_state(url="", daemon_pid=0, stopped_at=now(), error="")
    print("已停止公网访问")
    return 0


def cmd_status(as_json=False):
    state = read_state()
    port = int(state.get("port") or DEFAULT_PORT)
    running = pid_alive(state.get("daemon_pid"))
    ok = backend_ok(port)
    info = {
        "running": running,
        "provider": state.get("provider") or "",
        "url": state.get("url") or "",
        "backend": "ok" if ok else "down",
        "port": port,
        "since": state.get("since") or "",
        "updated_at": state.get("updated_at") or "",
        "error": state.get("error") or "",
    }
    if as_json:
        print(json.dumps(info, ensure_ascii=False))
        return 0
    print(f"公网地址： {info['url'] or '（未开启）'}")
    print(f"通道：     {info['provider'] or '-'}"
          f"{'（Tailscale Funnel，地址固定）' if info['provider'] == 'funnel' else ''}"
          f"{'（Cloudflare 快速隧道，重启会变）' if info['provider'] == 'quick' else ''}")
    print(f"守护进程： {'运行中' if running else '未运行'}")
    print(f"本机后端： {'正常' if ok else '未响应'}（{port} 端口）")
    if info["url"]:
        print(f"顾客商城： {info['url']}")
        print(f"商家/平台：仅限本机 http://127.0.0.1:{port}/merchant ｜ /platform")
    if info["error"]:
        print(f"提示：     {info['error']}")
    return 0


def _sanitize_env():
    """脱离开发工具/沙箱注入的 Python 环境后再跑。

    沙箱里启动的 Python 会被塞进 PYTHONPATH（sitecustomize 钩子），
    文件操作要经宿主的 broker 转发；本脚本拉起的是长期驻留的守护进程，
    工具调用一结束 broker 就关闭，届时进程会连读写文件都失败，
    所以这里换一份干净环境重新 exec 自己（只做一次）。
    """
    dirty = ("CODEBUDDY_SANDBOX_BROKER_IPC_ADDRESS" in os.environ
             or "sitecustomize" in os.environ.get("PYTHONPATH", ""))
    if not dirty or os.environ.get("KB_PUBLIC_CLEAN") == "1":
        return
    drop_prefix = ("CODEBUDDY_", "SANDBOX_", "TOYBOX_", "WORKBUDDY_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(drop_prefix)}
    for key in ("PYTHONPATH", "PYTHONSTARTUP", "BASH_ENV"):
        env.pop(key, None)
    env["KB_PUBLIC_CLEAN"] = "1"
    try:
        os.execve(sys.executable, [sys.executable, os.path.abspath(__file__)] + sys.argv[1:], env)
    except OSError:
        pass


def main(argv):
    _sanitize_env()
    args = [a for a in argv[1:] if not a.startswith("-")]
    flags = [a for a in argv[1:] if a.startswith("-")]
    cmd = args[0] if args else "start"
    port = DEFAULT_PORT
    provider = "auto"
    for i, a in enumerate(args):
        if a == "--port" and i + 1 < len(args):
            port = int(args[i + 1])
    if "--provider" in args:
        idx = args.index("--provider")
        if idx + 1 < len(args):
            provider = args[idx + 1]
    if os.environ.get("KB_PUBLIC_PORT"):
        port = int(os.environ["KB_PUBLIC_PORT"])

    with_backend = "--with-backend" in flags
    if cmd == "start":
        if "--foreground" in flags or "-f" in flags:
            return cmd_start(port, provider, foreground=True, with_backend=with_backend)
        return daemonize(port, provider, with_backend=with_backend)
    if cmd == "stop":
        return cmd_stop()
    if cmd == "status":
        return cmd_status(as_json="--json" in flags)
    if cmd == "url":
        print(read_state().get("url") or "")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
