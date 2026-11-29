#!/usr/bin/env python3
"""商城集群节点管理工具：让任意指定机器用一条命令加入订单计算集群。

A（种子节点，一条命令）:
    ./集群                   # 后台常驻；缺 Docker/MySQL/Tailscale 会自己开，
                             # A 自己也跑 Worker，不是只当报名处
    ./集群 seed              # 前台运行，Ctrl+C 停（调试时看实时日志用）
    ./集群 down              # 停止种子服务与本机 Worker
    ./集群 install           # 装到 PATH，之后任意目录直接敲 集群
    python 集群.py           # Windows

    # 会问一句「一共部署几台电脑（含本机 A）」，然后自动完成：
    # 构建/导出 Worker 镜像、创建 MySQL 账号、启动 8899 服务，
    # 并在终端打印其他机器要执行的那一条命令。
    # 不想交互：./集群 --nodes 3
    # 加机器：./集群 3（改大台数，立即生效，再把同一条命令发给新机器）

任意机器（B / C / D ...），粘贴 A 打印的那一段，每台完全相同：
    Windows（PowerShell 蓝色窗口，整段粘贴）:
        $Hosts='10.86.81.2,100.120.133.27'.Split(','); $p=8899; $h=$null
        $probe={ param($x) ... TcpClient.ConnectAsync($x,$p).Wait(2500) ... }
        foreach ($x in $Hosts) { if (& $probe $x) { $h=$x; break } }   # 局域网优先
        if (-not $h) { ...打印 tailscale status、启动并重试 30 秒... }
        if ($h) { 下载 /i.ps1 并执行 } else { 打印结论，绝不执行不存在的文件 }
    macOS / Linux:
        (curl ... H1/i || curl ... H2/i) && sh /tmp/kb-join.sh

    # 关键一：探测与自愈内联在粘贴的文本里，不依赖下载。
    #   早期版本先下载 /i.ps1 再执行、自愈写在脚本里，网络断了就下载不到脚本，
    #   自愈永远没机会跑，最后还去执行不存在的文件报 CommandNotFoundException。
    # 关键二：多地址。局域网优先 → 同一 Wi-Fi 下不需要 Tailscale、不需要任何账号；
    #   /env 再按请求来源下发对应的 Redis/MySQL 地址，避免「8899 通、3306 不通」。
    # 全 ASCII、不用 && / || / 三元，兼容 PowerShell 5.1，只给一种 Windows 写法。
    # 不用装 Python、不用先传文件、不用手填口令或节点名：
    # 节点名由 A 按到达顺序分配（B、C、D…），同一台机器重跑拿回原名。

集群状态（库存/锁/订单状态/队列）全部在 A 的 Redis 上，B/C/D 只是算力，关机不影响集群。
运维（把 python3 换成 python 即 Windows 写法）:
    ./集群 / down                                 # 启动（默认后台）/ 全部停止
    python3 集群.py status --seed 100.120.133.27   # 查看在线节点与还差几台
    python3 集群.py invite                         # 重新打印加入命令
    ./集群 forget C                                # 永久退役一台，名字可复用
    ./集群 stop                                    # 在要关的那台上：干净退出，只停本机 Worker
    python3 集群.py middleware                     # 查看/启动 A 上的 Redis
    python3 集群.py doctor --seed 100.120.133.27   # 诊断到 Redis/MySQL 的连通性
    python3 集群.py stop                           # 只停本机 Worker

原理:
    - 一条命令先做依赖自举：Docker Desktop/OrbStack、MySQL、Tailscale
      没开就自己开（macOS 用 open -g，不抢焦点；Linux 用 systemctl；
      Windows 用 net start / 直接拉 exe），起不来才提示要手工执行的那一条。
    - seed 是纯 HTTP 服务（标准库实现，无第三方依赖），端口 8899。
    - /env 返回节点启动所需的全部环境变量；/i、/i.ps1、/i.cmd 是自包含引导脚本；
      /slot 按来源 IP 分配节点名（幂等）。
    - Windows 粘贴的是内联 PowerShell 块（探测 + 拉起 Tailscale + 重试），
      通了才去下载 /i.ps1——自愈不依赖下载，所以「网络断=下载不到=自愈跑不了」
      这个死循环不存在。
    - 引导脚本负责：检查 Docker → 下载镜像 → docker load → 启动 Worker → 注册节点。
    - A 自己也会跑一个 Worker 容器（节点名 A），与本机 seed 同生共死由 down 统一停。
    - 每个 Worker 用同一消费组按分区分摊；Redis SET NX 抢占锁防重复落库。
    - 节点心跳写 Redis，status 通过 seed 查询已注册节点。
    - 默认后台常驻（subprocess 独立会话，Windows 用 DETACHED_PROCESS），
      输出写 集群日志.txt，PID 记在 集群状态.json，down 按 PID 停。

安全:
    - 默认由 seed 生成随机数据库口令，随 /env 下发（仅 Tailnet 内可达）。
      需要更严格时用 --no-share-password，此时口令只走命令行/环境变量。
    - seed 服务仅供 Tailnet 内部使用，不要暴露到公网。
"""
import argparse
import base64
import hmac
import html
import http.server
import json
import os
import secrets
import shutil
import signal
import socket
import string
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# 提示文案里用用户实际在用的解释器名：macOS 只带 python3，写 python 会 command not found
PY = os.path.basename(sys.executable or "") or "python3"
if PY.lower().endswith(".exe"):
    PY = PY[:-4]
# 端上提示用的最短可用命令：
#   Windows 没有 ./集群，只能走解释器；mac/Linux 若已 install 到 PATH，就用 集群
def _detect_cmd():
    if sys.platform.startswith("win"):
        return "python 集群.py"
    dirs = []
    if os.environ.get("KB_BIN_DIR"):
        dirs.append(Path(os.environ["KB_BIN_DIR"]).expanduser())
    dirs.append(Path.home() / ".local" / "bin")
    for d in dirs:
        link = d / "集群"
        try:
            if link.exists() and os.path.realpath(link) == os.path.realpath(ROOT / "集群"):
                return "集群"
        except Exception:
            pass
    return "./集群"


CMD = _detect_cmd()
STATE_FILE = ROOT / "集群状态.json"
IMAGE_TAR = ROOT / "B节点计算交付包" / "Worker镜像.tar"
SEED_PORT = int(os.environ.get("KB_CLUSTER_PORT", "8899"))
CONTAINER = "kb-order-worker"
IMAGE_NAME = os.environ.get("KB_IMAGE_NAME", "kb-order-worker:latest")
# 集群状态（库存/抢占锁/订单状态/消息队列）必须落在常开的 A 上，
# B/C/D 只是临时算力，随时可以关机走人。
REDIS_CONTAINER = "kb-redis"
REDIS_IMAGE = os.environ.get("KB_REDIS_IMAGE", "redis:6-alpine")
REDIS_PORT = int(os.environ.get("KB_REDIS_PORT", "6379"))
REDIS_VOLUME = "kb-redis-data"
DB_USER = "poc_worker"
DEFAULT_ALLOW_HOST = os.environ.get("KB_ALLOW_HOST", "100.%")
# Worker 建表会执行 CREATE TABLE IF NOT EXISTS / ALTER TABLE ADD COLUMN
GRANT_TABLES = ("order", "operate_log", "sku_stock", "stock_reservation",
                "stock_reservation_item", "logistics")
GRANT_PRIVS = "SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX"

# 容器出网自检脚本：在 Worker 镜像里跑，验证「容器」能否真的连上中间件。
# 梯子的 TUN / 全局模式经常只放行宿主机进程，容器经 Docker NAT 出去会被吞掉；
# 这种情况下宿主机 curl 通、容器里却不通，必须在启动前发现并切换网络模式。
PROBE_SCRIPT = r'''
import os, socket, sys


def _conn(host, port, timeout=5):
    return socket.create_connection((host, port), timeout)


def check_redis(host, port):
    s = _conn(host, port)
    s.settimeout(5)
    try:
        s.sendall(b"*1\r\n$4\r\nPING\r\n")
        data = s.recv(128)
    finally:
        s.close()
    if not any(x in data for x in (b"PONG", b"NOAUTH", b"LOADING")):
        raise OSError("不是 Redis 应答: %r" % data[:60])


def check_mysql(host, port):
    s = _conn(host, port)
    s.settimeout(5)
    try:
        data = s.recv(64)
    finally:
        s.close()
    if len(data) < 5:
        raise OSError("MySQL 无握手包: %r" % data[:20])


def check_tcp(host, port):
    _conn(host, port).close()


CHECK = {"redis": check_redis, "mysql": check_mysql, "kafka": check_tcp, "tcp": check_tcp}

ok = True
for item in os.environ.get("KB_PROBE_TARGETS", "").split(","):
    item = item.strip()
    if not item:
        continue
    kind, _, addr = item.partition("=")
    host, _, port = addr.rpartition(":")
    host = host.strip("[]")
    try:
        CHECK.get(kind.strip(), check_tcp)(host, int(port))
        print("  OK   %-6s %s:%s" % (kind.strip(), host, port))
    except Exception as exc:
        ok = False
        print("  FAIL %-6s %s:%s  %s: %s" % (kind.strip(), host, port,
                                             type(exc).__name__, exc))
sys.exit(0 if ok else 1)
'''
PROBE_B64 = base64.b64encode(PROBE_SCRIPT.encode("utf-8")).decode("ascii")
PROBE_CODE = ('import base64,os;'
              'exec(base64.b64decode(os.environ["KB_PROBE_B64"]).decode())')


def _log(msg):
    print(f"[集群] {msg}", flush=True)


def _mask_url_password(url):
    """把 redis://:口令@host:port/0 里的口令换成 ***（日志/终端提示用）。"""
    try:
        parsed = urllib.parse.urlsplit(url if "://" in url else "redis://" + url)
        if not parsed.password:
            return url
        tail = parsed.hostname or ""
        if parsed.port:
            tail += f":{parsed.port}"
        return f"{parsed.scheme}://{parsed.username or ''}:***@{tail}{parsed.path or ''}"
    except Exception:
        return url


def _mask(cmd):
    out = []
    hide_next = False
    for item in cmd:
        s = str(item)
        if hide_next:
            out.append("***")
            hide_next = False
            continue
        if s in ("-p", "--requirepass"):
            out.append(s)
            hide_next = True
            continue
        if s.startswith("-p") and len(s) > 2:
            out.append("-p***")
            continue
        if s.startswith("KB_DB_PASSWORD=") or s.startswith("--password="):
            out.append(s.split("=", 1)[0] + "=***")
            continue
        if s.startswith("KB_DIST_REDIS_URL="):
            out.append("KB_DIST_REDIS_URL=" + _mask_url_password(s.split("=", 1)[1]))
            continue
        if s.startswith("KB_PROBE_B64="):
            out.append("KB_PROBE_B64=***")
            continue
        out.append(s)
    return " ".join(out)


def _run(cmd, check=True, capture=False, env=None, quiet=False):
    if not quiet:
        _log("$ " + _mask(cmd))
    r = subprocess.run([str(x) for x in cmd], check=False,
                       capture_output=capture, text=True, env=env)
    if check and r.returncode != 0:
        detail = (r.stderr or "").strip()[:300] if capture else ""
        raise RuntimeError(f"命令失败（退出码 {r.returncode}）：{' '.join(str(x) for x in cmd)}"
                           + (f" — {detail}" if detail else ""))
    return r


def _docker_ok():
    return shutil.which("docker") is not None


# --------------------------------------------------------------------------
# 依赖自举：跑一条命令就够了，缺什么自己开
#   容器运行时（Docker Desktop / OrbStack / dockerd）、MySQL、Tailscale
#   每一步都打印做了什么；起不来才提示要人手工执行的那一条命令
# --------------------------------------------------------------------------

WORKERS = int(os.environ.get("KB_DIST_WORKERS", "4"))
DOCKER_DESKTOP_APPS = ("OrbStack", "Docker", "Rancher Desktop", "Podman Desktop")


def _which(*names):
    for name in names:
        path = shutil.which(name)
        if path:
            return path
    return None


def _run_soft(cmd, timeout=60):
    """执行一条命令，失败不抛异常，返回 (退出码, 合并输出)。用于探测/拉起服务。"""
    try:
        r = subprocess.run([str(x) for x in cmd], capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as exc:
        return 127, str(exc)


def _port_open(host, port, timeout=2):
    try:
        socket.create_connection((str(host), int(port)), timeout).close()
        return True
    except Exception:
        return False


def _docker_daemon_ok(cli):
    """有 docker 命令不等于守护进程活着（Docker Desktop 没启动时就是这样）。"""
    return _run_soft([cli, "info"], timeout=15)[0] == 0


def _start_docker():
    """确保容器运行时可用；返回运行时命令名，起不来返回 None。"""
    cli = _which("docker", "podman", "nerdctl")
    if not cli:
        return None
    if _docker_daemon_ok(cli):
        return cli

    _log(f"{os.path.basename(cli)} 已安装但没在运行，正在自动启动 ...")
    if sys.platform == "darwin":
        for app in DOCKER_DESKTOP_APPS:
            if _run_soft(["open", "-g", "-a", app], timeout=20)[0] == 0:
                _log(f"已拉起 {app}")
                break
    elif os.name == "nt":
        candidates = [
            os.path.expandvars(r"%LOCALAPPDATA%\Docker\Docker Desktop.exe"),
            r"C:\Program Files\Docker\Docker\Docker Desktop.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Podman\Podman Desktop.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Rancher Desktop\Rancher Desktop.exe"),
        ]
        for path in candidates:
            if path and os.path.exists(path):
                subprocess.Popen([path], close_fds=True,
                                 creationflags=0x00000008 | 0x00000200)
                _log(f"已拉起 {os.path.basename(path)}")
                break
    else:
        for cmd in (["systemctl", "start", "docker"],
                    ["sudo", "-n", "systemctl", "start", "docker"],
                    ["service", "docker", "start"],
                    ["systemctl", "start", "podman"]):
            if _run_soft(cmd, timeout=90)[0] == 0:
                _log("已启动：" + " ".join(cmd))
                break

    for _ in range(90):
        if _docker_daemon_ok(cli):
            _log(f"容器运行时就绪：{os.path.basename(cli)}")
            return cli
        time.sleep(2)
    return None


def _db_target():
    """从 config.json 取数据库地址；缺文件时给出可执行的下一步。"""
    cfg_file = ROOT / "config.json"
    if not cfg_file.exists():
        return None, None, ("缺少 config.json：先 cp config.example.json config.json，"
                            "再把数据库口令填进去")
    try:
        cfg = json.loads(cfg_file.read_text(encoding="utf-8")).get("database", {})
    except Exception as exc:
        return None, None, f"config.json 解析失败：{exc}"
    return str(cfg.get("host") or "127.0.0.1"), int(cfg.get("port") or 3306), ""


def _ensure_mysql():
    """MySQL 没监听就本机拉起（容器 / brew / systemctl / net start 依次尝试）。"""
    host, port, err = _db_target()
    if err:
        _log("警告：" + err)
        return False
    if _port_open(host, port):
        return True
    if host not in ("127.0.0.1", "localhost", "::1"):
        _log(f"警告：MySQL {host}:{port} 不可达；它不是本机服务，无法自动启动")
        return False

    _log(f"MySQL 没在 {port} 监听，正在自动启动 ...")

    # 1) 已有的 mysql / mariadb 容器（Exited 状态最常见）
    cli = _which("docker", "podman", "nerdctl")
    if cli and _docker_daemon_ok(cli):
        rc, out = _run_soft([cli, "ps", "-a", "--format", "{{.Names}}|{{.Image}}"])
        if rc == 0:
            for line in out.splitlines():
                name, _, image = line.partition("|")
                low = image.lower()
                if name and ("mysql" in low or "mariadb" in low):
                    if _run_soft([cli, "start", name], timeout=90)[0] == 0:
                        _log(f"已启动 MySQL 容器 {name}")
                        break

    # 2) 本机服务
    if not _port_open(host, port):
        if sys.platform == "darwin":
            brew = _which("brew")
            if brew:
                _, listing = _run_soft([brew, "services", "list"], timeout=60)
                installed = {l.split()[0] for l in listing.splitlines()[1:] if l.strip()}
                for svc in ("mysql", "mysql@8.4", "mysql@8.0", "mariadb"):
                    if svc in installed and _run_soft(
                            [brew, "services", "start", svc], timeout=120)[0] == 0:
                        _log(f"已启动 brew 服务 {svc}")
                        break
            if not _port_open(host, port):
                for starter in (_which("mysql.server"),
                                "/opt/homebrew/bin/mysql.server",
                                "/usr/local/mysql/support-files/mysql.server"):
                    if starter and os.path.exists(starter):
                        if _run_soft([starter, "start"], timeout=120)[0] == 0:
                            _log("已启动 mysql.server")
                            break
        elif os.name == "nt":
            for svc in ("MySQL80", "MySQL", "MariaDB"):
                if _run_soft(["net", "start", svc], timeout=120)[0] == 0:
                    _log(f"已启动服务 {svc}")
                    break
        else:
            for svc in ("mysql", "mysqld", "mariadb"):
                if _run_soft(["systemctl", "start", svc], timeout=120)[0] != 0:
                    _run_soft(["sudo", "-n", "systemctl", "start", svc], timeout=120)
                if _port_open(host, port):
                    break

    for _ in range(30):
        if _port_open(host, port, timeout=1):
            _log(f"MySQL 就绪：{host}:{port}")
            return True
        time.sleep(1)
    _log("MySQL 还是没起来，请手动执行："
         + ("brew services start mysql" if sys.platform == "darwin"
            else "net start MySQL80" if os.name == "nt"
            else "sudo systemctl start mysql"))
    return False


def _is_tailnet_ip(ip):
    parts = str(ip or "").split(".")
    if len(parts) != 4 or parts[0] != "100" or not all(p.isdigit() for p in parts):
        return False
    return 64 <= int(parts[1]) <= 127


def _tailnet_peers():
    """返回 [(ip, host, os, online_bool)]；没有 tailscale 时返回 []。

    走 `tailscale status --json` 而不是文本输出：文本里的 "offline" 是缓存快照，
    对端刚恢复时会继续显示离线，会让人误判成「B 没联网」，进而白折腾。
    """
    exe = _which("tailscale")
    if not exe:
        return []
    try:
        r = subprocess.run([exe, "status", "--json"], capture_output=True,
                           text=True, timeout=10)
        data = json.loads(r.stdout or "{}")
    except Exception:
        return []
    peers = []
    for _k, v in (data.get("Peer") or {}).items():
        ips = v.get("TailscaleIPs") or []
        ip = next((x for x in ips if _is_tailnet_ip(x)), "")
        if not ip:
            continue
        peers.append((ip, str(v.get("HostName") or ip), str(v.get("OS") or ""),
                      bool(v.get("Online"))))
    peers.sort(key=lambda x: x[0])
    return peers


def _tailscale_installed():
    if _which("tailscale"):
        return True
    if sys.platform == "darwin":
        return os.path.exists("/Applications/Tailscale.app")
    if os.name == "nt":
        return os.path.exists(r"C:\Program Files\Tailscale\tailscale.exe")
    return os.path.exists("/usr/bin/tailscaled") or os.path.exists("/usr/sbin/tailscaled")


def _ensure_tailscale():
    """尽量把 Tailscale 拉起来；没登录不阻塞部署，只提示。"""
    ip = _advertise_ip()
    if _is_tailnet_ip(ip):
        return ip
    if not _tailscale_installed():
        _log(f"提示：本机没装 Tailscale，将使用 {ip}；其他机器需在同一网段，"
             f"或装好 Tailscale 后再跑一次")
        return ip

    _log("没拿到 100.x 的 Tailscale 地址，尝试启动 Tailscale ...")
    if sys.platform == "darwin":
        _run_soft(["open", "-g", "-a", "Tailscale"], timeout=20)
    elif os.name == "nt":
        for path in (r"C:\Program Files\Tailscale\Tailscale.exe",
                     os.path.expandvars(r"%LOCALAPPDATA%\Tailscale\Tailscale.exe")):
            if os.path.exists(path):
                subprocess.Popen([path], close_fds=True, creationflags=0x00000008)
                break
    else:
        for cmd in (["systemctl", "start", "tailscaled"],
                    ["sudo", "-n", "systemctl", "start", "tailscaled"]):
            if _run_soft(cmd, timeout=60)[0] == 0:
                break

    for _ in range(20):
        ip = _advertise_ip()
        if _is_tailnet_ip(ip):
            _log(f"Tailscale 已连接：{ip}")
            return ip
        time.sleep(1)
    _log("仍未拿到 Tailscale 地址（可能未登录）。本机部署不受影响，"
         "但其他机器要加入必须连到同一个 Tailnet。")
    return _advertise_ip()


def _start_tailscale_keeper(advertise):
    """后台守护：A 的 Tailscale 掉线（休眠、断网、登出）时自动重连。

    A 是唯一持状态、唯一对外的节点，它一掉线整条加入链路就断。这里每 60 秒
    查一次 `tailscale ip -4`，拿不到地址就按平台把客户端拉起来。
    """
    if not _is_tailnet_ip(advertise) or not _tailscale_installed():
        return None

    def _bring_up():
        if sys.platform == "darwin":
            _run_soft(["open", "-g", "-a", "Tailscale"], timeout=20)
        elif os.name == "nt":
            for path in (r"C:\Program Files\Tailscale\Tailscale.exe",
                         os.path.expandvars(r"%LOCALAPPDATA%\Tailscale\Tailscale.exe")):
                if os.path.exists(path):
                    try:
                        subprocess.Popen([path], close_fds=True, creationflags=0x00000008)
                    except Exception:
                        pass
                    return
        else:
            for cmd in (["systemctl", "start", "tailscaled"],
                        ["sudo", "-n", "systemctl", "start", "tailscaled"]):
                if _run_soft(cmd, timeout=60)[0] == 0:
                    return

    def loop():
        while True:
            time.sleep(60)
            exe = _which("tailscale")
            if not exe:
                continue
            try:
                r = subprocess.run([exe, "ip", "-4"], capture_output=True,
                                   text=True, timeout=10)
                if (r.stdout or "").strip():
                    continue
            except Exception:
                continue
            _log("Tailscale 地址丢失，自动尝试重连 ...")
            _bring_up()

    t = threading.Thread(target=loop, name="tailscale-keeper", daemon=True)
    t.start()
    return t


def _ensure_runtime(need_docker=True, need_tailscale=True):
    """把部署必需、但经常忘记开的东西一次性拉起来。"""
    if need_docker:
        cli = _start_docker()
        if not cli:
            raise RuntimeError(
                "容器运行时没起来。请打开 Docker Desktop 或 OrbStack 后重试；"
                "Linux 执行 sudo systemctl start docker")
    _ensure_mysql()
    if need_tailscale:
        _ensure_tailscale()


_STATE_MEM = {}
_STATE_WARNED = False


def _load_state():
    """读状态文件；读不到就退回进程内副本。

    种子服务是长跑进程，状态写失败（只读磁盘、权限、沙箱包装器等）时
    不能因此让 /slot、/nodes 抛异常——那会让节点注册直接「Empty reply」。
    """
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return dict(_STATE_MEM)


def _save_state(data):
    """原子写状态文件；失败只告警一次，进程内副本仍然生效。"""
    global _STATE_WARNED
    _STATE_MEM.clear()
    _STATE_MEM.update(data)
    tmp = STATE_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except Exception as exc:
        try:
            tmp.unlink()
        except Exception:
            pass
        if not _STATE_WARNED:
            _STATE_WARNED = True
            _log(f"警告：集群状态写入失败（{exc.__class__.__name__}: {exc}）；"
                 f"本次运行改用内存状态，status 仍可用，重启后会丢失节点列表")


def _gen_password(length=20):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


# --------------------------------------------------------------------------
# 集群令牌：8899 种子服务的接口凭证
#   KB_CLUSTER_TOKEN 环境变量 > 集群状态.json 的 token > 新生成并写回状态文件
# 只下发在「加入命令」里；/health 与只读状态页保持开放，方便探活和浏览器查看。
# --------------------------------------------------------------------------

def _cluster_token():
    token = (os.environ.get("KB_CLUSTER_TOKEN") or "").strip()
    if token:
        return token
    state = _load_state()
    token = str(state.get("token") or "").strip()
    if token:
        return token
    token = secrets.token_urlsafe(24)
    state["token"] = token
    _save_state(state)
    return token


def _seed_api(base, path, token=""):
    """给需要令牌的 seed 接口拼上 ?token=（/health 与 / 不需要）。"""
    token = (token or _cluster_token()).strip()
    if not token:
        return base + path
    sep = "&" if "?" in path else "?"
    return f"{base}{path}{sep}token={urllib.parse.quote(token, safe='')}"


def _url_password(url):
    """从 redis://:<口令>@host:port/0 里取口令（取不到返回空串）。"""
    try:
        parsed = urllib.parse.urlsplit(url if "://" in url else "redis://" + url)
        return urllib.parse.unquote(parsed.password or "")
    except Exception:
        return ""


def _redis_password():
    """A 本机 Redis 的口令：KB_REDIS_PASSWORD > 状态文件 > 新生成并写回。"""
    env = (os.environ.get("KB_REDIS_PASSWORD") or "").strip()
    if env:
        return env
    state = _load_state()
    pw = str(state.get("redis_password") or "")
    if pw:
        return pw
    pw = secrets.token_urlsafe(18)
    state["redis_password"] = pw
    _save_state(state)
    return pw


# --------------------------------------------------------------------------
# 节点命名：所有机器执行的是同一条命令，名字由种子服务按到达顺序分配
#   A = 种子节点本身，第一台加入的叫 B，之后 C、D ...
#   同一台机器重跑同一条命令会拿回原来的名字（按来源 IP 复用），不会越加越多
# --------------------------------------------------------------------------
SLOT_LETTERS = "BCDEFGHIJKLMNOPQRSTUVWXYZ"
_SLOT_LOCK = threading.Lock()


def _alloc_slot(ip, hostname=""):
    with _SLOT_LOCK:
        state = _load_state()
        slots = state.setdefault("slots", {})
        for name, info in slots.items():
            if info.get("ip") == ip:
                info["hostname"] = hostname or info.get("hostname", "")
                info["seen_at"] = int(time.time())
                _save_state(state)
                return name
        used = set(slots)
        name = next((c for c in SLOT_LETTERS if c not in used), "")
        if not name:
            n = 1
            while f"N{n}" in used:
                n += 1
            name = f"N{n}"
        slots[name] = {"ip": ip, "hostname": hostname, "at": int(time.time())}
        _save_state(state)
        return name


def _next_slot_name(state=None):
    """下一个加入的机器会拿到什么名字（B、C、D…），用来在提示里说人话。"""
    state = state if isinstance(state, dict) else _load_state()
    used = set(state.get("slots") or {}) | set(state.get("nodes") or {})
    for c in SLOT_LETTERS:
        if c not in used:
            return c
    n = 1
    while f"N{n}" in used:
        n += 1
    return f"N{n}"


def _set_expect(total, quiet=False):
    """改「一共几台」。/nodes 每次都读状态文件，所以运行中的种子无需重启。"""
    state = _load_state()
    old = int(state.get("expect") or 0)
    if old == total:
        if not quiet:
            _log(f"预期台数未变（仍是 {total} 台）")
        return old
    state["expect"] = total
    _save_state(state)
    if not quiet:
        hint = "改了，立即生效（种子服务不用重启）"
        if total < old:
            hint += "；已经加入的机器不会被踢掉，要停某台请在那台执行 {} stop".format(CMD)
        _log(f"预期台数 {old} → {total} 台：{hint}")
    return old


def _ask_count(default, total_machines=True):
    """交互式问「一共几台」。非交互（管道 / 后台）时不阻塞，直接取默认值。"""
    if not sys.stdin.isatty():
        return default
    tip = "一共部署几台电脑（含本机 A）" if total_machines else "几台"
    while True:
        try:
            raw = input(f"\n{tip}？直接回车 = {default}：").strip()
        except (EOFError, KeyboardInterrupt):
            print("", flush=True)
            return default
        if not raw:
            return default
        if raw.isdigit() and 1 <= int(raw) <= 99:
            return int(raw)
        print("  请输入 1-99 之间的数字，或直接回车用默认值。", flush=True)


def _join_commands(advertise, hosts=None, token=""):
    """返回 (Windows 自包含块, macOS/Linux 一行)。

    两个关键设计：

    1. **探测与自愈内联在要粘贴的文本里。** 早期版本先 curl 下载 /i.ps1 再执行，
       自愈写在脚本里——网络断了就下载不到脚本，自愈永远没机会跑，最后还去执行
       不存在的文件，报 `The term ... is not recognized`。
    2. **多地址探测。** A 同时可能有局域网地址和 Tailscale 地址，这段命令挨个试，
       谁通就用谁。局域网优先，所以同 Wi-Fi 下**不需要 Tailscale、不需要登录任何账号**。

    Windows 块只依赖系统自带 PowerShell 5.1：全 ASCII、不用 && / || / 三元，
    只输出这一种写法，避免两种语法被一起粘进去。

    令牌：/env、/image、/slot、/nodes 都要求鉴权，所以下载地址直接拼上 ?token=。
    /health 是探测用的，不需要令牌。
    """
    hosts = list(hosts or _candidate_hosts(advertise))
    if not hosts:
        hosts = [advertise]
    base = f"http://{hosts[0]}:{SEED_PORT}"
    win = "\n".join([
        f"$Hosts='{','.join(hosts)}'.Split(','); $p={SEED_PORT}",
        "$probe={ param($x) try { $c=New-Object Net.Sockets.TcpClient; "
        "$r=$c.ConnectAsync($x,$p).Wait(2500); $c.Close(); $r } catch { $false } }",
        "$h=$null",
        "foreach ($x in $Hosts) { if (& $probe $x) { $h=$x; break } }",
        "if (-not $h) {",
        "  Write-Host \"[KB] A not reachable on: $($Hosts -join ', ') - starting Tailscale ...\" -ForegroundColor Yellow",
        '  $ts=@("$env:ProgramFiles\\Tailscale\\tailscale.exe",'
        '"${env:ProgramFiles(x86)}\\Tailscale\\tailscale.exe",'
        '"$env:LOCALAPPDATA\\Tailscale\\tailscale.exe") | '
        'Where-Object { Test-Path $_ } | Select-Object -First 1',
        "  if ($ts) { & $ts status; $ipn=Join-Path (Split-Path $ts) 'tailscale-ipn.exe'; "
        "if (Test-Path $ipn) { Start-Process $ipn -ErrorAction SilentlyContinue } }",
        "  for ($i=0; $i -lt 15 -and -not $h; $i++) { Start-Sleep 2; "
        "foreach ($x in $Hosts) { if (& $probe $x) { $h=$x; break } } }",
        "}",
        "if ($h) {",
        '  Write-Host "[KB] using A at $h" -ForegroundColor DarkGray',
        '  curl.exe --noproxy * -fsSL --connect-timeout 10 "http://$h`:$p/i.ps1?token=__TOKEN__" -o "$env:TEMP\\kb-join.ps1"',
        '  if ($LASTEXITCODE -eq 0) { powershell -nop -ep bypass -File "$env:TEMP\\kb-join.ps1" }',
        "  else { Write-Host '[KB] download failed - run this block again' -ForegroundColor Yellow }",
        "} else {",
        '  Write-Host "[KB] cannot reach A on $($Hosts -join \', \') :" -ForegroundColor Red',
        "  Write-Host '  1) same Wi-Fi as A? check both are on the same router/network'",
        "  Write-Host '  2) remote? Tailscale must be Connected on this PC (Logged out = sign in)'",
        "  Write-Host '  3) VPN/proxy TUN on? add 100.64.0.0/10 and the LAN subnet to its direct list'",
        "  Write-Host '  4) this PC asleep or shut down? wake it'",
        "  Write-Host '  5) A must be awake and the cluster service running'",
        "}",
    ])
    if len(hosts) == 1:
        sh = (f"curl --noproxy '*' -fsSL --connect-timeout 4 {base}/i?token=__TOKEN__ "
              f"-o /tmp/kb-join.sh && sh /tmp/kb-join.sh")
    else:
        tries = " || ".join(
            f"curl --noproxy '*' -fsSL --connect-timeout 3 http://{h}:{SEED_PORT}/i?token=__TOKEN__ -o /tmp/kb-join.sh"
            for h in hosts)
        sh = f"({tries}) && sh /tmp/kb-join.sh"
    token = (token or "").strip()
    if token:
        win = win.replace("__TOKEN__", token)
        sh = sh.replace("__TOKEN__", token)
    else:
        # 没有令牌（极少数：状态文件还没生成）：去掉参数，避免给出必然 403 的命令
        win = win.replace("?token=__TOKEN__", "")
        sh = sh.replace("?token=__TOKEN__", "")
    return win, sh


def _mysql_exec(sql_text):
    """以 root 执行一段 SQL（口令走 MYSQL_PWD，不走命令行与日志）。"""
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8")).get("database", {})
    env = dict(os.environ)
    env["MYSQL_PWD"] = str(cfg.get("password", ""))
    cmd = ["mysql", f"-h{cfg.get('host', '127.0.0.1')}",
           f"-P{cfg.get('port', 3306)}", f"-u{cfg.get('user', 'root')}"]
    _log("$ " + " ".join(cmd) + "  (SQL 走标准输入)")
    r = subprocess.run(cmd, input=sql_text, capture_output=True, text=True, env=env)
    if r.returncode != 0:
        detail = (r.stderr or "").strip()[:300]
        raise RuntimeError(f"执行 SQL 失败：{detail}")
    return r


def _ensure_mysql_account(password, allow_hosts):
    """幂等创建/更新计算节点用的 MySQL 账号（按来源网段授权，支持任意机器加入）。

    allow_hosts 可以是单个网段（旧写法）或列表：局域网直连需要额外一条
    `10.86.81.%` 之类的授权，否则 8899 通了、3306 会报 Access denied。
    """
    if isinstance(allow_hosts, str):
        allow_hosts = [allow_hosts]
    hosts = []
    for h in allow_hosts:
        h = (h or "").strip()
        if h and h not in hosts:
            hosts.append(h)
    chunks = []
    for host in hosts:
        grants = "\n".join(
            f"GRANT {GRANT_PRIVS} ON cs.`{t}` TO '{DB_USER}'@'{host}';"
            for t in GRANT_TABLES
        )
        chunks.append(
            f"CREATE USER IF NOT EXISTS '{DB_USER}'@'{host}' IDENTIFIED BY '{password}';\n"
            f"ALTER USER '{DB_USER}'@'{host}' IDENTIFIED BY '{password}';\n{grants}")
    sql = "-- 由 集群.py seed 自动生成\n" + "\n".join(chunks) + "\nFLUSH PRIVILEGES;\n"
    _mysql_exec(sql)
    for host in hosts:
        _log(f"MySQL 计算账号已就绪：{DB_USER}@{host}")


def _verify_mysql_account(password, host):
    """从 A 侧用计算账号连一次，验证授权与口令可用。"""
    env = dict(os.environ)
    env["MYSQL_PWD"] = password
    r = _run(["mysql", f"-h{host}", "-P3306", f"-u{DB_USER}", "-e",
              "SELECT 1 AS ok;"], check=False, capture=True, env=env)
    return r.returncode == 0, (r.stderr or "").strip()[:200]


def _redis_ping(host="127.0.0.1", port=None, password=""):
    """发一次真实 PING，确认 Redis 能应答（端口被监听不等于能用）。

    Redis 设了口令时必须先 AUTH，否则只会拿到 -NOAUTH。
    """
    port = port or REDIS_PORT
    try:
        with socket.create_connection((host, port), 3) as s:
            s.settimeout(3)
            if password:
                cmd = ("*2\r\n$4\r\nAUTH\r\n$%d\r\n%s\r\n"
                       % (len(password), password)).encode("utf-8")
                s.sendall(cmd)
                if b"+OK" not in s.recv(128):
                    return False
            s.sendall(b"*1\r\n$4\r\nPING\r\n")
            return b"PONG" in s.recv(128)
    except Exception:
        return False


def _ensure_local_redis(advertise):
    """确保 A 本机提供 Redis。

    集群的全部共享状态（库存预占、抢占锁、订单状态、节点心跳、消息队列）
    都放在这里，因此它不能落在临时机器上。
    本机已有 Redis 就复用；没有就用容器起一个，开启 AOF，重启不丢预占。

    返回 Redis 口令（容器用 --requirepass 启动，节点靠 redis://:<口令>@ 连接）。
    """
    password = _redis_password()
    if _redis_ping(password=password):
        _log(f"本机 Redis 已在运行（127.0.0.1:{REDIS_PORT}），直接复用")
        return password

    if not _docker_ok():
        raise RuntimeError("本机没有可用的 Redis，也没有 docker —— 集群需要一台常开的 Redis")

    # 旧部署的 kb-redis 是无口令启动的：重建一次让 --requirepass 生效。
    # 数据在命名卷里（AOF），重建不丢；别人的 Redis 一律不碰，只报错让人指定口令。
    r = _run(["docker", "inspect", "-f", "{{.State.Running}}", REDIS_CONTAINER],
             check=False, capture=True, quiet=True)
    ours = r.returncode == 0
    if ours:
        cmdline = _run(["docker", "inspect", "-f", "{{json .Config.Cmd}}", REDIS_CONTAINER],
                       check=False, capture=True, quiet=True).stdout or ""
        running = r.stdout.strip() == "true"
        if "requirepass" not in cmdline and (not running or _redis_ping()):
            _log(f"Redis 容器 {REDIS_CONTAINER} 还是无口令的旧实例，"
                 f"重建为带口令（数据卷 {REDIS_VOLUME} 保留，AOF 不丢）...")
            _run(["docker", "rm", "-f", REDIS_CONTAINER], check=False, capture=True)
            ours = False

    if not ours:
        # 端口被占但当前口令 PING 不通：是别人的 Redis，不能再起一个抢端口
        try:
            socket.create_connection(("127.0.0.1", REDIS_PORT), 2).close()
            raise RuntimeError(
                f"本机 {REDIS_PORT} 端口已被占用，但用当前口令 PING 不通（可能设了别的密码）。"
                f"请设置 KB_REDIS_PASSWORD 为它的口令，"
                f"或改用 --redis-url redis://:<口令>@<主机>:{REDIS_PORT}/0 指定它")
        except RuntimeError:
            raise
        except Exception:
            pass

    r = _run(["docker", "inspect", "-f", "{{.State.Running}}", REDIS_CONTAINER],
             check=False, capture=True, quiet=True)
    if r.returncode == 0:
        if r.stdout.strip() != "true":
            _log(f"Redis 容器 {REDIS_CONTAINER} 已存在但未运行，正在启动 ...")
            _run(["docker", "start", REDIS_CONTAINER], capture=True)
    else:
        _log("在 A 上启动 Redis 容器（库存 / 锁 / 订单状态 / 消息队列共用，已设口令）...")
        _run(["docker", "run", "-d", "--name", REDIS_CONTAINER,
              "--restart", "unless-stopped",
              "-p", f"0.0.0.0:{REDIS_PORT}:6379",
              "-v", f"{REDIS_VOLUME}:/data",
              REDIS_IMAGE, "redis-server",
              "--requirepass", password,
              "--appendonly", "yes",
              "--maxmemory", "512mb",
              "--maxmemory-policy", "noeviction"])

    for _ in range(20):
        if _redis_ping(password=password):
            _log(f"Redis 就绪：{advertise}:{REDIS_PORT}（需要口令）")
            return password
        time.sleep(1)
    logs = _run(["docker", "logs", "--tail", "20", REDIS_CONTAINER],
                check=False, capture=True)
    print((logs.stdout or "") + (logs.stderr or ""), flush=True)
    raise RuntimeError("Redis 启动后仍无响应，请检查 docker logs " + REDIS_CONTAINER)


def _ensure_remote_redis(url):
    """使用外部 Redis 时先验活：seed 起来了但 Worker 全连不上，是最难查的故障。"""
    parsed = urllib.parse.urlsplit(url if "://" in url else "redis://" + url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or REDIS_PORT
    if not _redis_ping(host, port, _url_password(url)):
        raise RuntimeError(f"外部 Redis {host}:{port} 无响应（或口令不对）；"
                           f"请先启动它，或不传 --redis-url 用 A 本机 Redis")
    _log(f"外部 Redis 可用：{host}:{port}")


WORKER_SCHEMA = "3"   # 与 分布式/Dockerfile.worker 的 LABEL kb.worker.schema 对应


def _image_schema():
    r = _run(["docker", "image", "inspect", "-f",
              '{{index .Config.Labels "kb.worker.schema"}}', IMAGE_NAME],
             check=False, capture=True, quiet=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def _image_id(ref=IMAGE_NAME):
    r = _run(["docker", "image", "inspect", "-f", "{{.Id}}", ref],
             check=False, capture=True, quiet=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def _ensure_image():
    """确保 Worker 镜像存在且包含下单依赖；缺失或旧版本就重建。"""
    if not _docker_ok():
        raise RuntimeError("未找到 docker，无法构建/加载 Worker 镜像")
    r = _run(["docker", "image", "inspect", IMAGE_NAME], check=False, capture=True)
    if r.returncode == 0:
        schema = _image_schema()
        if schema == WORKER_SCHEMA:
            _log("Worker 镜像已存在")
            return
        _log(f"Worker 镜像版本过旧（{schema or '无标记'}），自动重建 ...")
    else:
        _log("Worker 镜像不存在，开始构建")
    build = ROOT / "分布式" / "构建Worker镜像.sh"
    if not build.exists():
        raise RuntimeError(f"未找到构建脚本 {build}")
    _run(["sh", str(build)])


# --------------------------------------------------------------------------
# 引导脚本模板（seed 动态注入地址与参数）
# --------------------------------------------------------------------------

JOIN_SH = r"""#!/bin/sh
# 商城计算节点一键加入脚本（由 A 的 seed 服务动态生成，无需手工修改）
set -eu
HOSTS='__HOSTS__'
PORT=8899
CONTAINER='kb-order-worker'
say() { printf '[集群] %s\n' "$*"; }
die() { printf '[集群] 失败：%s\n' "$*" >&2; exit 1; }

# A 可能有多个地址（局域网 / Tailscale），挨个探测，用第一个通的。
# 这样既不需要 Tailscale 账号登录，也不需要对方知道 A 在哪个网段。
probe_http() {
  if command -v curl >/dev/null 2>&1; then
    curl --noproxy '*' -fsS -m 3 "$1/health" >/dev/null 2>&1
  else
    wget -q -T 3 -O /dev/null "$1/health" >/dev/null 2>&1
  fi
}
SEED=''
for H in $HOSTS; do
  if probe_http "http://$H:$PORT"; then
    SEED="http://$H:$PORT"; say "找到种子节点：$SEED"; break
  fi
  say "  $H 不通，换下一个"
done
[ -n "$SEED" ] || die "A 的地址都不通（$HOSTS）。确认 A 上 seed 在跑，且两台机器在同一 Wi-Fi 或同一 Tailnet。"

say "本机加入计算集群，种子节点 $SEED"
say "系统：$(uname -s 2>/dev/null || echo unknown) $(uname -m 2>/dev/null || echo '')"

# 集群通信走 Tailnet，必须绕开系统代理/梯子（梯子不认识 100.x 地址）
unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY

# 容器运行时：docker 优先，其次 podman / nerdctl（Linux 常见）
RT=''
for c in docker podman nerdctl; do
  if command -v "$c" >/dev/null 2>&1; then RT="$c"; break; fi
done
if [ -z "$RT" ]; then
  die "未找到容器运行时。本机需要 Docker 或 podman；手机/平板系统（鸿蒙、iOS、Android）无法运行容器，不能承担计算任务。"
fi
say "容器运行时：$RT"
$RT info >/dev/null 2>&1 || die "$RT 未运行，请先启动（Linux: sudo systemctl start docker 或 podman）"

ENVFILE=$(mktemp)
if command -v curl >/dev/null 2>&1; then
  curl --noproxy '*' -fsS "$SEED/env?token=__TOKEN__" -o "$ENVFILE" || die "连不上种子节点（确认 A 上 seed 仍在运行、网络没有中断）"
else
  wget -qO "$ENVFILE" "$SEED/env?token=__TOKEN__" || die "连不上种子节点（确认 A 上 seed 仍在运行、网络没有中断）"
fi
get() { sed -n "s/^$1=//p" "$ENVFILE" | head -n 1 | tr -d '\r'; }
IMAGE=$(get KB_IMAGE)
IMAGE_ID=$(get KB_IMAGE_ID)
DB_HOST=$(get KB_DB_HOST)
DB_PORT=$(get KB_DB_PORT)
DB_USER=$(get KB_DB_USER)
DB_PASS=$(get KB_DB_PASSWORD)
DB_NAME=$(get KB_DB_NAME)
REDIS_URL=$(get KB_DIST_REDIS_URL)
BACKEND=$(get KB_DIST_BACKEND)
KAFKA=$(get KB_DIST_KAFKA_BROKERS)
TOPIC=$(get KB_DIST_TOPIC)
GROUP=$(get KB_DIST_CONSUMER_GROUP)
[ -n "$BACKEND" ] || BACKEND=redis
[ -n "$IMAGE" ] || die "/env 返回异常，未拿到 KB_IMAGE"
if [ -z "$DB_PASS" ]; then DB_PASS="${KB_DB_PASSWORD:-}"; fi
[ -n "$DB_PASS" ] || die "缺少数据库口令，请设置环境变量 KB_DB_PASSWORD 后重试"

# 节点名：优先环境变量，否则向种子服务申请（同一台机器重跑会拿回原来的名字）
NODE="${KB_NODE_NAME:-}"
if [ -z "$NODE" ]; then
  HN=$(hostname 2>/dev/null | tr -d '"\\' || echo unknown)
  SLOT=$(curl --noproxy '*' -fsS -X POST "$SEED/slot?token=__TOKEN__" -H 'Content-Type: application/json' \
         -d "{\"hostname\":\"$HN\"}" 2>/dev/null \
         | sed -n 's/.*"name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' || true)
  NODE="$SLOT"
fi
[ -n "$NODE" ] || NODE=$(hostname 2>/dev/null || echo node)
WORKERS="${KB_DIST_WORKERS:-4}"
say "节点=$NODE 进程=$WORKERS MySQL=$DB_HOST Redis=$REDIS_URL"

LOCAL_IMAGE_ID=""
if $RT image inspect "$IMAGE" >/dev/null 2>&1; then
  LOCAL_IMAGE_ID=$($RT image inspect -f '{{.Id}}' "$IMAGE" 2>/dev/null || true)
fi
# 本地没有、或者和 A 上的不是同一个镜像（A 重建过）都要重新拉一次。
# 只判断「本地有没有」会让节点永远停在旧镜像上，A 修好的 Worker 传不过去。
NEED_IMAGE=0
if [ -z "$IMAGE_ID" ]; then
  # 老版本 seed 不下发 IMAGE_ID，退回旧行为：本地没有才下载
  [ -n "$LOCAL_IMAGE_ID" ] || NEED_IMAGE=1
elif [ "$LOCAL_IMAGE_ID" != "$IMAGE_ID" ]; then
  NEED_IMAGE=1
fi
if [ "$NEED_IMAGE" = "1" ]; then
  if [ -n "$LOCAL_IMAGE_ID" ]; then
    say "Worker 镜像有更新，重新下载（约 47MB）..."
  else
    say "首次加入：下载 Worker 镜像（约 47MB）..."
  fi
  TAR="${TMPDIR:-/tmp}/kb-worker.tar"
  if command -v curl >/dev/null 2>&1; then
    curl --noproxy '*' -fsS "$SEED/image?token=__TOKEN__" -o "$TAR" || die "镜像下载失败"
  else
    wget -qO "$TAR" "$SEED/image?token=__TOKEN__" || die "镜像下载失败"
  fi
  say "加载镜像 ..."
  $RT load -i "$TAR" >/dev/null || die "$RT load 失败"
  rm -f "$TAR"
else
  say "Worker 镜像已是最新，跳过下载"
fi

# 容器出网自检：梯子的 TUN / 全局模式常只放行宿主机进程，
# 容器经 Docker NAT 出去会被吞掉（宿主机 curl 通、容器里不通）。
REDIS_HP=$(printf '%s' "$REDIS_URL" | sed -e 's#^[A-Za-z0-9+.-]*://##' -e 's#/.*##' -e 's#.*@##')
TARGETS="redis=$REDIS_HP,mysql=$DB_HOST:$DB_PORT"
if [ "$BACKEND" = "kafka" ] && [ -n "$KAFKA" ]; then
  KAFKA_HP=$(printf '%s' "$KAFKA" | sed -e 's/,.*//' -e 's#.*@##')
  TARGETS="$TARGETS,kafka=$KAFKA_HP"
fi
PROBE_B64='__PROBE_B64__'
PROBE_CODE='import base64,os;exec(base64.b64decode(os.environ["KB_PROBE_B64"]).decode())'
probe() {
  $RT run --rm --network "$1" --entrypoint python \
    -e "KB_PROBE_TARGETS=$TARGETS" -e "KB_PROBE_B64=$PROBE_B64" \
    "$IMAGE" -c "$PROBE_CODE" 2>&1
}
NETMODE=bridge
say "自检：容器能否访问 Redis / MySQL ..."
if probe bridge; then
  say "自检通过（bridge 网络）"
elif probe host; then
  NETMODE=host
  say "bridge 不通但 host 通：已自动切换 host 网络（绕过梯子对容器流量的劫持）"
else
  say "容器在 bridge 与 host 两种网络下都连不上集群，逐项检查："
  say "  1) A 上的 Redis 与 MySQL 是否在运行：在 A 执行 docker ps"
  say "  2) A 的防火墙是否放行了本机。只放行某一台的话，其它机器都连不上："
  say "     Windows（管理员）: New-NetFirewallRule -DisplayName KB-Cluster-Allow-Tailnet -Direction Inbound -Protocol TCP -LocalPort 6379,3306 -RemoteAddress 100.64.0.0/10 -Action Allow"
  say "     Linux: sudo ufw allow from 100.64.0.0/10 to any port 6379 proto tcp"
  say "  3) 梯子 TUN/全局模式：给 Tailnet 加直连规则，Clash 示例 IP-CIDR,100.64.0.0/10,DIRECT"
  say "  4) 本机 Docker 不支持 host 网络时，只能靠第 2、3 条解决"
  die "容器无法访问 Redis / MySQL"
fi

$RT rm -f "$CONTAINER" >/dev/null 2>&1 || true
say "启动 Worker 容器 ..."
$RT run -d --name "$CONTAINER" --restart unless-stopped --network "$NETMODE" \
  -e "KB_DB_HOST=$DB_HOST" -e "KB_DB_PORT=$DB_PORT" \
  -e "KB_DB_USER=$DB_USER" -e "KB_DB_PASSWORD=$DB_PASS" -e "KB_DB_NAME=$DB_NAME" \
  -e "KB_DIST_REDIS_URL=$REDIS_URL" -e "KB_DIST_BACKEND=$BACKEND" \
  -e "KB_DIST_KAFKA_BROKERS=$KAFKA" \
  -e "KB_DIST_TOPIC=$TOPIC" -e "KB_DIST_CONSUMER_GROUP=$GROUP" \
  -e "KB_DIST_NODE_NAME=$NODE" -e "KB_DIST_WORKERS=$WORKERS" \
  "$IMAGE" >/dev/null || die "容器启动失败"

sleep 6
RUNNING=$($RT inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null || echo false)
if [ "$RUNNING" != "true" ]; then
  say "容器未能保持运行，最近日志："
  $RT logs --tail 40 "$CONTAINER" 2>&1 || true
  die "Worker 启动后退出。常见原因：A 的 MySQL/Redis 未放行、口令错误、梯子劫持了 Tailnet 流量。"
fi
say "容器运行中，最近日志："
$RT logs --tail 12 "$CONTAINER" 2>&1 || true

BODY=$(printf '{"name":"%s","workers":%s,"hostname":"%s"}' "$NODE" "$WORKERS" "$(hostname 2>/dev/null || echo unknown)")
if command -v curl >/dev/null 2>&1; then
  curl --noproxy '*' -fsS -X POST "$SEED/nodes?token=__TOKEN__" -H 'Content-Type: application/json' -d "$BODY" >/dev/null 2>&1 \
    && say "节点已注册到种子服务" || say "警告：节点注册失败（不影响 Worker 运行）"
fi

say "完成。实时日志：$RT logs -f kb-order-worker"
say "停止本机计算：$RT rm -f kb-order-worker"
"""


JOIN_PS1 = r"""# 商城计算节点一键加入脚本（由 A 的 seed 服务动态生成）
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Hosts = '__HOSTS__'.Split(',')
$Seed = ''
$Container = 'kb-order-worker'

# 集群通信走 Tailnet，必须绕开系统代理/梯子（梯子不认识 100.x 地址）
$env:HTTP_PROXY = ''
$env:HTTPS_PROXY = ''
$env:ALL_PROXY = ''
$env:NO_PROXY = '*'
try { [System.Net.WebRequest]::DefaultWebProxy = New-Object System.Net.WebProxy } catch { }

function Info([string]$m) { Write-Host "[集群] $m" -ForegroundColor Cyan }
function Warn([string]$m) { Write-Host "[集群] $m" -ForegroundColor Yellow }
function Fail([string]$m) { Write-Host "[集群] 失败：$m" -ForegroundColor Red; exit 1 }

# A 可能有多个地址（局域网 / Tailscale），挨个探测，用第一个通的。
$found = $false
foreach ($h in $Hosts) {
    try {
        $c = New-Object Net.Sockets.TcpClient
        $okp = $c.ConnectAsync($h, 8899).Wait(2500)
        $c.Close()
        if ($okp) { $Seed = "http://$h`:8899"; $found = $true; Info "找到种子节点：$Seed"; break }
    } catch { }
    Info "  $h 不通，换下一个"
}
if (-not $found) { $Seed = '__SEED__'; Warn "A 的地址都不通（$($Hosts -join ', ')），按 $Seed 继续尝试" }

Info "本机加入计算集群，种子节点 $Seed"

# 1. Docker
$ver = ''
try { $ver = (& docker version --format '{{.Server.Version}}' 2>$null | Out-String).Trim() } catch { $ver = '' }
if ($LASTEXITCODE -ne 0 -or -not $ver) {
    Fail 'Docker 未运行。请先启动 Docker Desktop，等提示 Engine running 后重试。'
}
Info "Docker $ver 就绪"

# 2. 集群参数
Info '获取集群参数 ...'
try {
    $resp = Invoke-WebRequest -Uri "$Seed/env?token=__TOKEN__" -UseBasicParsing -TimeoutSec 20
} catch {
    Fail "连不上种子节点。请确认 Tailscale 已连接、A 上的 seed 仍在运行。原始错误：$($_.Exception.Message)"
}
$map = @{}
foreach ($line in ($resp.Content -split "`r?`n")) {
    if ($line -match '^([A-Z0-9_]+)=(.*)$') { $map[$Matches[1]] = $Matches[2] }
}
if (-not $map.ContainsKey('KB_IMAGE')) { Fail '/env 返回内容异常，未找到 KB_IMAGE' }

$dbPass = ''
if ($map.ContainsKey('KB_DB_PASSWORD')) { $dbPass = $map['KB_DB_PASSWORD'] }
if (-not $dbPass) { $dbPass = $env:KB_DB_PASSWORD }
if (-not $dbPass) { Fail '缺少数据库口令，请先设置环境变量 KB_DB_PASSWORD 再运行' }

$nodeName = $env:KB_NODE_NAME
if (-not $nodeName) {
    try {
        $slotBody = @{ hostname = $env:COMPUTERNAME } | ConvertTo-Json -Compress
        $slot = Invoke-RestMethod -Method Post -Uri "$Seed/slot?token=__TOKEN__" -UseBasicParsing -TimeoutSec 20 `
            -ContentType 'application/json; charset=utf-8' `
            -Body ([Text.Encoding]::UTF8.GetBytes($slotBody))
        $nodeName = $slot.name
    } catch { }
}
if (-not $nodeName) { $nodeName = $env:COMPUTERNAME }
$workers = $env:KB_DIST_WORKERS
if (-not $workers) { $workers = '4' }
Info "节点=$nodeName 进程=$workers MySQL=$($map['KB_DB_HOST']) Redis=$($map['KB_DIST_REDIS_URL'])"

# 3. 镜像（本地没有，或与 A 上的不是同一个镜像，都要重新拉一次）
$localImageId = ''
& docker image inspect $map['KB_IMAGE'] 2>$null | Out-Null
if ($LASTEXITCODE -eq 0) {
    $localImageId = [string](& docker image inspect -f '{{.Id}}' $map['KB_IMAGE'] 2>$null)
    $localImageId = $localImageId.Trim()
}
$wantImageId = ''
if ($map.ContainsKey('KB_IMAGE_ID')) { $wantImageId = $map['KB_IMAGE_ID'] }
$needImage = $false
if (-not $localImageId) {
    $needImage = $true
} elseif ($wantImageId -and $localImageId -ne $wantImageId) {
    $needImage = $true
}
if ($needImage) {
    $tmpDir = $env:TEMP
    if (-not $tmpDir) { $tmpDir = [IO.Path]::GetTempPath() }
    $tar = Join-Path $tmpDir 'kb-worker.tar'
    if ($localImageId) {
        Info 'Worker 镜像有更新，重新下载（约 47MB，请稍候）...'
    } else {
        Info '首次加入：下载 Worker 镜像（约 47MB，请稍候）...'
    }
    try {
        Invoke-WebRequest -Uri "$Seed/image?token=__TOKEN__" -OutFile $tar -UseBasicParsing -TimeoutSec 900
    } catch {
        Fail "镜像下载失败：$($_.Exception.Message)"
    }
    Info '加载镜像 ...'
    & docker load -i $tar | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail 'docker load 失败' }
    Remove-Item $tar -Force -ErrorAction SilentlyContinue
} else {
    Info 'Worker 镜像已是最新，跳过下载'
}

# 3.5 容器出网自检（梯子的 TUN / 全局模式常吞掉容器流量）
$backend = 'redis'
if ($map.ContainsKey('KB_DIST_BACKEND') -and $map['KB_DIST_BACKEND']) { $backend = $map['KB_DIST_BACKEND'] }
$redisHp = ($map['KB_DIST_REDIS_URL'] -replace '^[A-Za-z0-9+.-]*://', '' -replace '/.*$', '' -replace '^.*@', '')
$targets = "redis=$redisHp,mysql=$($map['KB_DB_HOST']):$($map['KB_DB_PORT'])"
if ($backend -eq 'kafka' -and $map.ContainsKey('KB_DIST_KAFKA_BROKERS') -and $map['KB_DIST_KAFKA_BROKERS']) {
    $kafkaHp = (($map['KB_DIST_KAFKA_BROKERS'] -split ',')[0] -replace '^.*@', '')
    $targets = "$targets,kafka=$kafkaHp"
}
$probeB64 = '__PROBE_B64__'
$probeCode = 'import base64,os;exec(base64.b64decode(os.environ["KB_PROBE_B64"]).decode())'
function Test-ContainerNet([string]$mode) {
    $out = & docker run --rm --network $mode --entrypoint python `
        -e "KB_PROBE_TARGETS=$targets" -e "KB_PROBE_B64=$probeB64" `
        $map['KB_IMAGE'] -c $probeCode 2>&1
    $code = $LASTEXITCODE
    $out | ForEach-Object { Write-Host "    $_" }
    return ($code -eq 0)
}
$netMode = 'bridge'
Info '自检：容器能否访问 Redis / MySQL ...'
if (Test-ContainerNet 'bridge') {
    Info '自检通过（bridge 网络）'
} elseif (Test-ContainerNet 'host') {
    $netMode = 'host'
    Info 'bridge 不通但 host 通：已自动切换 host 网络（绕过梯子对容器流量的劫持）'
} else {
    Warn '容器在两种网络下都连不上集群，逐项检查：'
    Warn '  1) A 上的 Redis 与 MySQL 是否在运行：在 A 执行 docker ps'
    Warn '  2) A 的防火墙是否放行了本机（只放行某一台的话其它机器都连不上）'
    Warn '     Windows 管理员: New-NetFirewallRule -DisplayName KB-Cluster-Allow-Tailnet -Direction Inbound -Protocol TCP -LocalPort 6379,3306 -RemoteAddress 100.64.0.0/10 -Action Allow'
    Warn '  3) 梯子 TUN/全局模式：给 Tailnet 加直连规则，Clash 示例 IP-CIDR,100.64.0.0/10,DIRECT'
    Warn '  4) 本机 Docker 不支持 host 网络时，只能靠第 2、3 条解决'
    Fail '容器无法访问 Redis / MySQL'
}

# 4. 启动容器
& docker rm -f $Container 2>$null | Out-Null
$runArgs = @(
    'run', '-d', '--name', $Container, '--restart', 'unless-stopped', '--network', $netMode,
    '-e', "KB_DB_HOST=$($map['KB_DB_HOST'])",
    '-e', "KB_DB_PORT=$($map['KB_DB_PORT'])",
    '-e', "KB_DB_USER=$($map['KB_DB_USER'])",
    '-e', "KB_DB_PASSWORD=$dbPass",
    '-e', "KB_DB_NAME=$($map['KB_DB_NAME'])",
    '-e', "KB_DIST_BACKEND=$backend",
    '-e', "KB_DIST_REDIS_URL=$($map['KB_DIST_REDIS_URL'])",
    '-e', "KB_DIST_TOPIC=$($map['KB_DIST_TOPIC'])",
    '-e', "KB_DIST_CONSUMER_GROUP=$($map['KB_DIST_CONSUMER_GROUP'])",
    '-e', "KB_DIST_NODE_NAME=$nodeName",
    '-e', "KB_DIST_WORKERS=$workers"
)
if ($map.ContainsKey('KB_DIST_KAFKA_BROKERS') -and $map['KB_DIST_KAFKA_BROKERS']) {
    $runArgs += @('-e', "KB_DIST_KAFKA_BROKERS=$($map['KB_DIST_KAFKA_BROKERS'])")
}
$runArgs += @($map['KB_IMAGE'])
Info '启动 Worker 容器 ...'
& docker @runArgs | Out-Null
if ($LASTEXITCODE -ne 0) { Fail '容器启动失败，请执行 docker logs kb-order-worker 查看原因' }

# 5. 确认存活
Start-Sleep -Seconds 6
$running = (& docker inspect -f '{{.State.Running}}' $Container 2>$null | Out-String).Trim()
if ($running -ne 'true') {
    Warn '容器未能保持运行，最近日志：'
    & docker logs --tail 40 $Container 2>&1
    Fail 'Worker 启动后退出。常见原因：A 的 MySQL/Redis 未放行、口令错误。'
}
Info '容器运行中，最近日志：'
& docker logs --tail 12 $Container 2>&1

# 6. 注册节点
$w = 4
try { $w = [int]$workers } catch { $w = 4 }
$body = @{ name = $nodeName; workers = $w; hostname = $env:COMPUTERNAME } | ConvertTo-Json -Compress
try {
    Invoke-RestMethod -Method Post -Uri "$Seed/nodes?token=__TOKEN__" -ContentType 'application/json; charset=utf-8' `
        -Body ([Text.Encoding]::UTF8.GetBytes($body)) -UseBasicParsing | Out-Null
    Info '节点已注册到种子服务'
} catch {
    Warn "节点注册失败（不影响 Worker 运行）：$($_.Exception.Message)"
}

Info '完成。实时日志：docker logs -f kb-order-worker'
Info '停止本机计算：docker rm -f kb-order-worker'
"""


# Windows 通用入口：.cmd 由 cmd.exe 解释，PowerShell 里也能直接执行，
# 所以同一段命令在蓝窗口/黑窗口都能跑。全 ASCII，避免代码页 936 乱码。
JOIN_CMD = r"""@echo off
setlocal
title KB cluster join
set "H=__ADVERTISE__"
set "P=__PORT__"
set "F=%TEMP%\kb-join.ps1"
echo [KB] checking A (%H%:%P%) ...
call :probe
if not errorlevel 1 goto download
echo [KB] A not reachable, starting Tailscale ...
if exist "%ProgramFiles%\Tailscale\tailscale-ipn.exe" start "" "%ProgramFiles%\Tailscale\tailscale-ipn.exe"
set /a N=0
:retry
set /a N+=1
if %N% gtr 8 goto giveup
ping -n 3 127.0.0.1 >nul
call :probe
if errorlevel 1 goto retry
:download
echo [KB] downloading join script ...
curl.exe --noproxy * -fsSL --connect-timeout 10 "http://%H%:%P%/i.ps1?token=__TOKEN__" -o "%F%"
if errorlevel 1 goto dlfail
powershell -nop -ep bypass -File "%F%"
exit /b %errorlevel%
:dlfail
echo [KB] download failed - run the same command again
exit /b 1
:probe
powershell -nop -ep bypass -Command "try{$c=New-Object Net.Sockets.TcpClient;if(-not $c.ConnectAsync('%H%',%P%).Wait(2500)){exit 1};$c.Close();exit 0}catch{exit 1}"
exit /b %errorlevel%
:giveup
echo [KB] still cannot reach A (%H%:%P%)
echo   1^) Tailscale installed + Connected on this PC ^(tray icon^)
echo   2^) if a VPN/proxy TUN is on, add 100.64.0.0/10 to its direct list
echo   3^) on A: run the cluster command, then cluster status
exit /b 1
"""


def _advertise_ip():
    """未显式指定时，自动取本机 Tailscale 地址。"""
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip().splitlines()[0]
    except Exception:
        pass
    try:
        out = subprocess.run(
            ["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "ip", "-4"],
            capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip().splitlines()[0]
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _lan_ip():
    """本机局域网地址（默认路由那块网卡）。不依赖 Tailscale。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))          # 只选路由，不发包
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return ""


def _tailnet_ip():
    """Tailscale 地址；没装/没登录返回空串。"""
    for cmd in (["tailscale", "ip", "-4"],
                ["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "ip", "-4"]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if out.returncode == 0 and out.stdout.strip():
                ip = out.stdout.strip().splitlines()[0].strip()
                if ip:
                    return ip
        except Exception:
            continue
    return ""


def _is_private_ip(ip):
    try:
        a, b = [int(x) for x in ip.split(".")[:2]]
    except Exception:
        return False
    return a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)


def _candidate_hosts(advertise=""):
    """节点可以拿来连 A 的地址，顺序即探测顺序。

    局域网排第一：同一 Wi-Fi 下不需要 Tailscale，也就不需要任何账号登录。
    advertise（默认是 Tailscale 地址）其次，最后再用 tailnet 地址兜底。
    """
    hosts = []
    for h in (_lan_ip(), (advertise or "").strip(), _tailnet_ip()):
        if h and h not in hosts:
            hosts.append(h)
    return hosts


def _lan_grant_hosts(hosts):
    """把局域网地址折算成 MySQL 授权用的来源网段（如 10.86.81.%）。"""
    out = []
    for h in hosts:
        if _is_private_ip(h) and not h.startswith("100."):
            out.append(".".join(h.split(".")[:3]) + ".%")
    return out


class SeedContext:
    def __init__(self, advertise, password, share_password, redis_url, kafka_brokers,
                 mysql_host, allow_host, backend="redis", expect=0,
                 hosts=None, redis_local=False, redis_password="", token=""):
        self.advertise = advertise
        self.expect = int(expect or 0)
        self.password = password
        self.share_password = share_password
        self.redis_url = redis_url
        self.redis_password = redis_password or _url_password(redis_url)
        self.kafka_brokers = kafka_brokers
        self.mysql_host = mysql_host
        self.allow_host = allow_host
        self.backend = backend
        self.hosts = list(hosts or [mysql_host])
        # Redis 跑在 A 本机时，给每个节点下发「它自己连得通的那个地址」，
        # 而不是固定一个 Tailscale 地址——这样没有 Tailscale 也能跑。
        self.redis_local = bool(redis_local)
        # 种子服务令牌：/env、/config、/nodes、/image、/slot 都要校验它
        self.token = token or _cluster_token()
        # 镜像 ID 也下发给节点：本地已有镜像但 ID 对不上，说明 A 重建过，
        # 节点会重新下载——否则修好的 Worker 逻辑永远传不过去。
        self.image_id = _image_id() or ""

    def resolved_host(self, host=""):
        """节点该用的 A 地址。

        始终返回 --advertise 指定的地址（通常是 Tailscale IP），不用请求来源的
        Host 头。原因：节点可能经局域网 IP 访问种子，但数据面（MySQL/Redis）走
        的是 Tailnet；若按 Host 头下发局域网地址，节点连 3306/6379 会超时。
        只有 advertise 未配置时才退回 Host 头。
        """
        if self.mysql_host:
            return self.mysql_host
        host = (host or "").strip().strip("[]")
        if not host or host in ("127.0.0.1", "localhost", "0.0.0.0", "::1"):
            return host or "127.0.0.1"
        return host

    def config(self, host=""):
        host = self.resolved_host(host)
        redis_url = self.redis_url
        if self.redis_local:
            auth = f":{urllib.parse.quote(self.redis_password, safe='')}@" if self.redis_password else ""
            redis_url = f"redis://{auth}{host}:{REDIS_PORT}/0"
        return {
            "mysql_host": host,
            "mysql_port": 3306,
            "mysql_user": DB_USER,
            "mysql_db": "cs",
            "redis_url": redis_url,
            "backend": self.backend,
            "kafka_brokers": self.kafka_brokers,
            "topic": "poc.orders",
            "consumer_group": "poc-order-workers",
            "image": IMAGE_NAME,
            "image_id": self.image_id,
        }

    def env_text(self, host=""):
        cfg = self.config(host)
        lines = [f"KB_DB_HOST={cfg['mysql_host']}",
                 f"KB_DB_PORT={cfg['mysql_port']}",
                 f"KB_DB_USER={cfg['mysql_user']}",
                 f"KB_DB_NAME={cfg['mysql_db']}",
                 f"KB_DIST_BACKEND={cfg['backend']}",
                 f"KB_DIST_REDIS_URL={cfg['redis_url']}",
                 f"KB_DIST_TOPIC={cfg['topic']}",
                 f"KB_DIST_CONSUMER_GROUP={cfg['consumer_group']}",
                 f"KB_IMAGE={cfg['image']}",
                 f"KB_IMAGE_ID={cfg.get('image_id') or ''}"]
        if cfg["kafka_brokers"]:
            lines.append(f"KB_DIST_KAFKA_BROKERS={cfg['kafka_brokers']}")
        if self.share_password:
            lines.append(f"KB_DB_PASSWORD={self.password}")
        return "\n".join(lines) + "\n"


def _make_handler(ctx):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            _log("HTTP " + (fmt % args))

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            elif isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _script(self, text, bom=False):
            # PowerShell 5.1 需要 BOM 才能正确识别 UTF-8 中文；sh 绝不能带 BOM
            payload = text.encode("utf-8")
            if bom:
                payload = b"\xef\xbb\xbf" + payload
            self._send(200, payload, ctype="text/plain; charset=utf-8")

        def _authed(self):
            """校验集群令牌：X-Seed-Token 头或 ?token=，常数时间比较。"""
            want = str(getattr(ctx, "token", "") or "")
            if not want:
                return False
            supplied = (self.headers.get("X-Seed-Token") or "").strip()
            if not supplied:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                supplied = (query.get("token") or [""])[0].strip()
            if not supplied:
                return False
            return hmac.compare_digest(supplied, want)

        def _deny(self):
            self._send(403, {"ok": False, "error": "seed 未授权"})

        def _req_host(self):
            """Host 头 → 这个节点实际连得到的 A 地址。

            节点从局域网进来就下发局域网地址，从 Tailscale 进来就下发 Tailscale
            地址。否则「8899 通了、6379/3306 却连不上」这种半通状态很难排查。
            """
            raw = (self.headers.get("Host") or "").strip()
            if raw.startswith("[") and "]" in raw:
                return raw[1:raw.index("]")]
            return raw.rsplit(":", 1)[0] if ":" in raw else raw

        def do_GET(self):
            try:
                self._do_get()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:                     # 单个请求出错不能拖垮服务
                _log(f"GET {self.path} 处理失败：{exc.__class__.__name__}: {exc}")
                try:
                    self._send(500, {"ok": False, "error": str(exc)[:200]})
                except Exception:
                    pass

        def _do_get(self):
            path = self.path.split("?", 1)[0]
            # 只读状态页与 /health 保持开放（A 本机探活、浏览器看进度都用它们）
            if path not in ("/", "/index.html", "/health") and not self._authed():
                _log(f"拒绝未授权访问：{path}（{self.client_address[0]}）")
                self._deny()
                return
            if path in ("/", "/index.html"):
                self._send(200, _status_page(ctx.advertise), ctype="text/html; charset=utf-8")
            elif path == "/health":
                self._send(200, {"ok": True, "role": "seed", "advertise": ctx.advertise})
            elif path == "/config":
                self._send(200, ctx.config(self._req_host()))
            elif path == "/env":
                self._send(200, ctx.env_text(self._req_host()),
                           ctype="text/plain; charset=utf-8")
            elif path in ("/join.sh", "/i"):
                self._script(JOIN_SH
                             .replace("__HOSTS__", " ".join(ctx.hosts))
                             .replace("__SEED__", f"http://{ctx.hosts[0]}:{SEED_PORT}")
                             .replace("__TOKEN__", ctx.token)
                             .replace("__PROBE_B64__", PROBE_B64))
            elif path in ("/join.ps1", "/i.ps1"):
                self._script(JOIN_PS1
                             .replace("__HOSTS__", ",".join(ctx.hosts))
                             .replace("__SEED__", f"http://{ctx.hosts[0]}:{SEED_PORT}")
                             .replace("__TOKEN__", ctx.token)
                             .replace("__PROBE_B64__", PROBE_B64), bom=True)
            elif path in ("/join.cmd", "/i.cmd"):
                self._script(JOIN_CMD.replace("__ADVERTISE__", ctx.hosts[0])
                             .replace("__PORT__", str(SEED_PORT))
                             .replace("__TOKEN__", ctx.token))
            elif path == "/image":
                if not IMAGE_TAR.exists():
                    self._send(404, {"error": "镜像文件不存在，请先在 A 执行 seed 导出"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(IMAGE_TAR.stat().st_size))
                self.end_headers()
                with IMAGE_TAR.open("rb") as f:
                    shutil.copyfileobj(f, self.wfile)
            elif path == "/nodes":
                st = _load_state()
                self._send(200, {"expect": int(st.get("expect") or ctx.expect or 0),
                                 "seed": st.get("seed") or ctx.advertise,
                                 "nodes": st.get("nodes", {}),
                                 "slots": st.get("slots", {})})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                self._do_post()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                _log(f"POST {self.path} 处理失败：{exc.__class__.__name__}: {exc}")
                try:
                    self._send(500, {"ok": False, "error": str(exc)[:200]})
                except Exception:
                    pass

        def _do_post(self):
            path = self.path.split("?", 1)[0]
            # 所有写入接口（/slot、/nodes）都必须带令牌：禁止请求触发任何授权动作
            if not self._authed():
                _log(f"拒绝未授权写入：{path}（{self.client_address[0]}）")
                self._deny()
                return
            if path == "/slot":
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    info = json.loads(self.rfile.read(length) or b"{}")
                except Exception:
                    info = {}
                # MySQL 授权只在 seed 启动时按已知网段做，这里不再按来源动态 GRANT
                name = _alloc_slot(self.client_address[0], str(info.get("hostname") or ""))
                _log(f"分配节点名 {name}（{self.client_address[0]}）")
                self._send(200, {"ok": True, "name": name})
                return
            if path != "/nodes":
                self._send(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            try:
                info = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, {"error": "invalid json"})
                return
            name = str(info.get("name") or "").strip()
            if not name:
                self._send(400, {"error": "缺少节点名"})
                return
            state = _load_state()
            nodes = state.setdefault("nodes", {})
            info["joined_at"] = int(time.time())
            info["ip"] = self.client_address[0]
            nodes[name] = info
            _save_state(state)
            _log(f"节点 {name} 已注册（{info['ip']}，{info.get('workers', '?')} 进程）")
            self._send(200, {"ok": True, "name": name})

    return Handler


def _status_page(advertise):
    """浏览器打开 http://A:8899/ 时看到的状态页。

    原来根路径是 404 JSON，把地址敲进浏览器只会看到 {"error": "not found"}，
    很像「服务打不开了」。这里给一个人能看懂的页面：谁在线、还差几台、
    下一个节点叫什么、加入命令是什么。
    """
    state = _load_state()
    expect = int(state.get("expect") or 0)
    nodes = state.get("nodes") or {}
    stats = _node_stats()
    if stats is None:
        online = len(nodes) + 1
        note = "Redis 心跳读不到，这里按历史注册表估算"
    else:
        online = 1 + len([n for n in nodes if n in stats])
        note = ""
    missing = max(expect - online, 0) if expect else 0
    hosts = _candidate_hosts(advertise) or [advertise]
    token = _cluster_token()
    sh_cmd = _join_commands(advertise, hosts, token)[1]
    # 状态页是开放页面（不带令牌也能看），绝不能把令牌印进 HTML
    if token:
        sh_cmd = sh_cmd.replace(token, "<TOKEN-见A终端>")
    nxt = _next_slot_name(state)

    rows = []
    a = (stats or {}).get("A")
    rows.append((
        "A（种子）", socket.gethostname(), advertise,
        a["workers"] if a else "—", a["processed"] if a else "—",
        True if a else False, "运行中" if a else "本机 Worker 未运行",
    ))
    for name in sorted(nodes):
        info = nodes[name]
        st = (stats or {}).get(name)
        rows.append((
            name, str(info.get("hostname") or "—"), str(info.get("ip") or "—"),
            st["workers"] if st else "—", st["processed"] if st else "—",
            bool(st), "运行中" if st else "已掉线",
        ))

    body_rows = "".join(
        "<tr><td><b>{}</b></td><td>{}</td><td class=mono>{}</td><td>{}</td><td>{}</td>"
        "<td><span class=\"tag {}\">{}</span></td></tr>".format(
            html.escape(n), html.escape(h), html.escape(ip),
            html.escape(str(w)), html.escape(str(p)),
            "ok" if live else "muted", html.escape(txt))
        for n, h, ip, w, p, live, txt in rows
    )
    total_workers = sum((stats or {}).get(k, {}).get("workers", 0) for k in (stats or {}))
    total_done = sum((stats or {}).get(k, {}).get("processed", 0) for k in (stats or {}))

    if expect and missing:
        head = f"还差 {missing} 台"
        sub = f"下一个加入的机器会拿到节点名 <b>{html.escape(nxt)}</b>"
        cmd_html = f"<pre>{html.escape(sh_cmd)}</pre>"
        tip = ("Windows 用终端里 <code>集群 invite</code> 打印的 PowerShell 那一段；"
               "<code>/i.ps1</code> 等下载地址需要带令牌，请用 <code>集群 invite</code> 给出的完整命令。")
    elif expect:
        head = "已全部到齐"
        sub = f"要加机器：先执行 <code>{CMD} --nodes {expect + 1}</code>"
        cmd_html = ""
        tip = ""
    else:
        head = "还没设置预期台数"
        sub = f"在 A 上执行 <code>{CMD}</code> 或 <code>{CMD} --nodes 3</code>"
        cmd_html = ""
        tip = ""

    kpi_expect = f" / {expect}" if expect else ""
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>商城集群 · A（种子）</title>
<style>
:root{{color-scheme:light dark;--bg:#f6f7f9;--card:#fff;--fg:#1f2430;--dim:#6b7280;
--line:#e5e7eb;--ok:#0f9d58;--warn:#b45309}}
@media (prefers-color-scheme:dark){{:root{{--bg:#111318;--card:#1a1d23;--fg:#e8eaf0;
--dim:#9aa2b1;--line:#2a2f38;--ok:#3ddc84;--warn:#f0b100}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}}
main{{max-width:880px;margin:0 auto;padding:34px 20px 64px}}
h1{{font-size:21px;margin:0 0 4px}}
h2{{font-size:15px;margin:30px 0 10px;color:var(--dim);font-weight:600;
letter-spacing:.02em;text-transform:uppercase}}
.sub{{color:var(--dim);font-size:13px;margin:0 0 20px}}
.kpis{{display:flex;gap:12px;flex-wrap:wrap}}
.kpi{{flex:1 1 150px;background:var(--card);border:1px solid var(--line);
border-radius:10px;padding:14px 16px}}
.kpi b{{display:block;font-size:24px;line-height:1.2;font-variant-numeric:tabular-nums}}
.kpi span{{color:var(--dim);font-size:12px}}
table{{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);
border-radius:10px;overflow:hidden;font-size:14px}}
th,td{{padding:9px 12px;text-align:left;border-bottom:1px solid var(--line)}}
th{{font-size:12px;color:var(--dim);font-weight:600;background:transparent}}
tr:last-child td{{border-bottom:0}}
.mono{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}}
.tag{{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;
border:1px solid var(--line);color:var(--dim)}}
.tag.ok{{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 40%,transparent)}}
.box{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px}}
pre{{margin:12px 0 0;padding:12px 14px;background:var(--bg);border:1px solid var(--line);
border-radius:8px;overflow-x:auto;font-size:12px;line-height:1.5;
font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap;word-break:break-all}}
code{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;
background:var(--bg);border:1px solid var(--line);border-radius:5px;padding:1px 5px}}
a{{color:#4b6cf5}}
.foot{{margin-top:26px;color:var(--dim);font-size:12px}}
</style></head><body><main>
<h1>商城集群 <span class="tag ok">种子服务在线</span></h1>
<p class="sub">A 的地址：{' / '.join(html.escape(h) for h in hosts)} · 端口 {SEED_PORT}
{('· ' + html.escape(note)) if note else ''}</p>

<div class="kpis">
  <div class="kpi"><b>{online}{kpi_expect}</b><span>在线 / 预期（含 A）</span></div>
  <div class="kpi"><b>{total_workers}</b><span>Worker 进程</span></div>
  <div class="kpi"><b>{total_done:,}</b><span>本次运行处理</span></div>
  <div class="kpi"><b>{missing if expect else '—'}</b><span>还没加入</span></div>
</div>

<h2>计算节点</h2>
<table><thead><tr><th>节点</th><th>主机名</th><th>IP</th><th>进程</th><th>处理</th>
<th>状态</th></tr></thead><tbody>{body_rows}</tbody></table>

<h2>{html.escape(head)}</h2>
<div class="box">
  <div>{sub}</div>
  {cmd_html}
  {f'<p class="sub" style="margin:10px 0 0">{tip}</p>' if tip else ''}
</div>

<p class="foot">这个页面只读，不改集群状态 · 命令行：<code>{CMD} status</code> /
<code>{CMD} invite</code> / <code>{CMD} --nodes N</code></p>
</main></body></html>"""


def _print_invite(advertise, total, online=None, hosts=None):
    """打印「发给其他机器的那一条命令」。所有机器共用同一条，节点名自动分配。"""
    hosts = list(hosts or _candidate_hosts(advertise)) or [advertise]
    token = _cluster_token()
    win, sh = _join_commands(advertise, hosts, token)
    others = max(total - 1, 0)
    missing = None if online is None else max(total - online, 0)
    print("", flush=True)
    if missing == 0:
        print(f"========== 已全部到齐：{online} / {total} 台（含 A）==========", flush=True)
        print(f"要加机器：先 {CMD} --nodes {total + 1}，再把新给出的命令发到那台执行", flush=True)
        print("=" * 60, flush=True)
        return
    if others == 0:
        print("========== 本次只部署本机 A，不需要发给别的电脑 ==========", flush=True)
        print(f"以后要加机器：{CMD} --nodes <总台数>（例如 {CMD} --nodes 3）", flush=True)
        print("==========================================================", flush=True)
        return
    if missing:
        head = f"========== 还差 {missing} 台：把下面这段原样发给它执行（已加入的不用重跑）=========="
    else:
        head = f"========== 另外 {others} 台，每台执行一次（命令完全相同）=========="
    print(head, flush=True)
    win_block = "\n".join("  " + ln for ln in win.splitlines())
    print(f"Windows（PowerShell 蓝色窗口，整段粘贴；会自己挑一个通得上的 A 地址）:\n{win_block}", flush=True)
    print(f"macOS / Linux:\n  {sh}", flush=True)
    print("", flush=True)
    if online is not None:
        print(f"当前在线 {online} / 预期 {total} 台（含 A）", flush=True)
    print(f"A 的可用地址：{', '.join(hosts)}（局域网优先，Tailscale 只作兜底）", flush=True)
    print("对方整段粘贴即可；同一 Wi-Fi 下不需要 Tailscale，也不需要登录任何账号。", flush=True)
    print("如果是 CMD 黑窗口：先输入 powershell 回车，再粘贴上面的块。", flush=True)
    print("节点名由 A 按到达顺序自动分配，这台会拿到 "
          f"{_next_slot_name()}；对方不用填 IP、口令或名字。", flush=True)
    print(f"查看进度：{CMD} status", flush=True)
    print(f"加机器 / 改台数：{CMD} --nodes <总台数>（例如 {CMD} --nodes 3）", flush=True)
    print("命令里已自带集群令牌（KB_CLUSTER_TOKEN）：只发给要加入的机器，不要外发到群聊 / 工单 / 截图。", flush=True)
    print("=" * 60, flush=True)
    print("", flush=True)


def _container_env(name=CONTAINER):
    """读容器当前的环境变量，用来判断地址是否过期。"""
    r = _run(["docker", "inspect", "-f", "{{json .Config.Env}}", name],
             check=False, capture=True, quiet=True)
    if r.returncode != 0:
        return {}
    try:
        items = json.loads((r.stdout or "").strip() or "[]")
    except Exception:
        return {}
    out = {}
    for item in items:
        if isinstance(item, str) and "=" in item:
            key, value = item.split("=", 1)
            out[key] = value
    return out


def _ensure_local_worker(ctx):
    """A 自己也算一个计算节点：本机 Worker 没跑就自动拉起来。

    以前只有 B/C/D 在算，A 只当「报名处」，白白闲着。这里复用 join 的
    容器出网自检：bridge 不通（梯子 TUN）就自动切 host。
    """
    if not _docker_ok():
        return

    # 先算出现在应该用什么地址，再和正在跑的容器比对：换了 Wi-Fi / DHCP 变了之后，
    # 旧容器还在用旧 IP，会一直连不上 MySQL（表现为 Worker 反复重启、心跳消失）。
    local_host = (ctx.hosts or [ctx.mysql_host])[0]
    cfg = ctx.config(local_host)
    env = {
        "KB_IMAGE": IMAGE_NAME,
        "KB_DB_HOST": cfg["mysql_host"],
        "KB_DB_PORT": "3306",
        "KB_DB_USER": DB_USER,
        "KB_DB_NAME": "cs",
        "KB_DIST_BACKEND": ctx.backend,
        "KB_DIST_REDIS_URL": cfg["redis_url"],
        "KB_DIST_TOPIC": "poc.orders",
        "KB_DIST_CONSUMER_GROUP": "poc-order-workers",
    }
    if not env["KB_DB_HOST"] or not env["KB_DIST_REDIS_URL"]:
        return

    r = _run(["docker", "inspect", "-f", "{{.State.Running}}", CONTAINER],
             check=False, capture=True, quiet=True)
    if r.returncode == 0 and r.stdout.strip() == "true":
        current = _run(["docker", "inspect", "-f", "{{.Image}}", CONTAINER],
                       check=False, capture=True, quiet=True).stdout.strip()
        cur_env = _container_env()
        same_image = bool(current) and current == _image_id()
        same_db = cur_env.get("KB_DB_HOST") == env["KB_DB_HOST"]
        same_redis = cur_env.get("KB_DIST_REDIS_URL") == env["KB_DIST_REDIS_URL"]
        if same_image and same_db and same_redis:
            _log("本机 Worker 已在运行（节点 A，地址与镜像都是最新），直接复用")
            return
        why = []
        if not same_image:
            why.append("镜像有更新")
        if not same_db or not same_redis:
            why.append(f"数据库/Redis 地址变了（{cur_env.get('KB_DB_HOST') or '未知'} → {env['KB_DB_HOST']}）")
        _log(f"本机 Worker 需要重建（{'，'.join(why)}）...")

    targets = _targets_from_env(env)
    netmode = "bridge"
    ok, out = _probe_network(env["KB_IMAGE"], targets, "bridge")
    if not ok:
        _log("本机 Worker 在 bridge 网络下连不上集群，改用 host 重试 ...")
        ok2, out2 = _probe_network(env["KB_IMAGE"], targets, "host")
        if ok2:
            netmode = "host"
            _log("host 网络可用（已绕过梯子对容器流量的劫持）")
        else:
            _log("警告：本机 Worker 自检失败，A 暂不参与计算（B/C/D 不受影响）")
            for line in (out + "\n" + out2).splitlines():
                if line.strip():
                    _log("  " + line.strip())
            return

    _run(["docker", "rm", "-f", CONTAINER], check=False, capture=True, quiet=True)
    _run(["docker", "run", "-d", "--name", CONTAINER, "--restart", "unless-stopped",
          "--network", netmode,
          "-e", f"KB_DB_HOST={env['KB_DB_HOST']}",
          "-e", f"KB_DB_PORT={env['KB_DB_PORT']}",
          "-e", f"KB_DB_USER={env['KB_DB_USER']}",
          "-e", f"KB_DB_PASSWORD={ctx.password}",
          "-e", f"KB_DB_NAME={env['KB_DB_NAME']}",
          "-e", f"KB_DIST_BACKEND={ctx.backend}",
          "-e", f"KB_DIST_REDIS_URL={env['KB_DIST_REDIS_URL']}",
          "-e", f"KB_DIST_TOPIC={env['KB_DIST_TOPIC']}",
          "-e", f"KB_DIST_CONSUMER_GROUP={env['KB_DIST_CONSUMER_GROUP']}",
          "-e", "KB_DIST_NODE_NAME=A",
          "-e", f"KB_DIST_WORKERS={WORKERS}",
          env["KB_IMAGE"]])
    _log(f"本机 Worker 已启动（节点 A，{WORKERS} 进程）")


def cmd_seed(args):
    _ensure_runtime(need_docker=True, need_tailscale=not args.advertise)

    advertise = args.advertise or _advertise_ip()
    mysql_host = args.mysql_host or advertise
    # 节点可用的 A 地址：局域网优先，Tailscale 兜底。
    # 局域网直连不依赖任何账号登录，这是「不想用 Tailscale」时的主通道。
    hosts = _candidate_hosts(advertise)
    state = _load_state()

    # 先问台数，再干重活：构建/导出镜像要好几分钟，别让人干等
    total = args.nodes or _ask_count(int(state.get("expect") or 2))
    total = max(1, min(int(total), 99))
    if total > 1:
        _log(f"本次计划 {total} 台（含本机 A），稍后给出另外 {total - 1} 台要执行的命令")
    else:
        _log(f"本次只部署本机 A（之后可用 {CMD} invite 再拉机器）")

    # 口令：显式指定 > 复用上次生成 > 新生成
    if args.db_password:
        password = args.db_password
        if state.get("db_password") and state["db_password"] != password:
            _log("注意：口令已变更，已在运行的节点需要用新口令重新执行 join")
    elif state.get("db_password"):
        password = state["db_password"]
        _log("复用上次生成的数据库口令（存于 集群状态.json，已 gitignore）")
    else:
        password = _gen_password()
        _log("未指定 --db-password，已自动生成随机口令")

    _ensure_image()
    IMAGE_TAR.parent.mkdir(parents=True, exist_ok=True)
    _log("导出 Worker 镜像供其他机器下载 ...")
    _run(["docker", "save", IMAGE_NAME, "-o", str(IMAGE_TAR)])
    _log(f"镜像已导出：{IMAGE_TAR.name}（{IMAGE_TAR.stat().st_size / 1048576:.1f} MB）")

    # 集群状态必须在常开的 A 上：B/C/D 只是临时算力
    if args.redis_url:
        redis_url = args.redis_url
        redis_password = _url_password(redis_url)
        _ensure_remote_redis(redis_url)
    else:
        redis_password = _ensure_local_redis(advertise)
        auth = f":{urllib.parse.quote(redis_password, safe='')}@" if redis_password else ""
        redis_url = f"redis://{auth}{advertise}:{REDIS_PORT}/0"
        _log(f"集群状态与队列走 A 本机 Redis：{advertise}:{REDIS_PORT}（需要口令）")

    backend = args.backend
    kafka_brokers = ""
    if backend == "kafka":
        if not args.kafka_brokers:
            raise RuntimeError("--backend kafka 需要同时提供 --kafka-brokers host:9092")
        kafka_brokers = args.kafka_brokers
        _log(f"队列后端：Kafka（{kafka_brokers}）")
    else:
        _log("队列后端：Redis Streams（与库存共用 A 的 Redis，无需 Kafka）")

    # 可达性自检：先报出来，免得 B 加入时才发现连不上
    probe_env = {"KB_DIST_REDIS_URL": redis_url,
                 "KB_DIST_BACKEND": backend,
                 "KB_DIST_KAFKA_BROKERS": kafka_brokers}
    for kind, host, port, ok, err in _probe_host(_targets_from_env(probe_env)):
        _log(f"中间件 {kind:<6} {host}:{port} " +
             ("可达" if ok else f"不可达 — {err}"))

    # 授权网段：显式 allow_host + 本机局域网网段（局域网直连需要）
    grant_hosts = [args.allow_host] + _lan_grant_hosts(hosts)
    _ensure_mysql_account(password, grant_hosts)
    for h in hosts:
        ok, err = _verify_mysql_account(password, h)
        if ok:
            _log(f"账号连通性验证通过（{DB_USER} -> {h}:3306）")
        else:
            _log(f"警告：用 {DB_USER} 连 {h}:3306 失败：{err}")

    ctx = SeedContext(
        advertise=advertise, password=password, share_password=not args.no_share_password,
        redis_url=redis_url, kafka_brokers=kafka_brokers,
        mysql_host=mysql_host, allow_host=args.allow_host, backend=backend,
        expect=total, hosts=hosts, redis_local=not args.redis_url,
        redis_password=redis_password, token=_cluster_token(),
    )

    state["seed"] = advertise
    state["db_password"] = password
    state["allow_host"] = args.allow_host
    state["redis_url"] = redis_url
    state["redis_password"] = redis_password
    state["token"] = ctx.token
    state["backend"] = backend
    state["expect"] = total
    state["updated_at"] = int(time.time())
    _save_state(state)

    try:
        server = http.server.ThreadingHTTPServer(("0.0.0.0", SEED_PORT), _make_handler(ctx))
    except OSError as exc:
        if getattr(exc, "errno", None) in (48, 98, 10048):
            raise RuntimeError(
                f"端口 {SEED_PORT} 已被占用：可能已有种子服务在跑"
                f"（{CMD} status 看一眼，或 {CMD} down 停掉后台服务）") from exc
        raise
    _log(f"集群状态：Redis {advertise}:{REDIS_PORT}（在 A 上，B 关机不影响）")
    _log(f"集群令牌：{ctx.token}（存于 {STATE_FILE.name}，可用 KB_CLUSTER_TOKEN 覆盖）")
    print("令牌作用：/env、/config、/nodes、/image、/slot 都要校验它；"
          "加入命令已自带令牌，不要外发（/health 与状态页保持开放）。", flush=True)
    _log(f"种子服务已启动，本机可用地址：{', '.join(hosts)}（Ctrl+C 停止，已加入的节点不受影响）")
    _print_invite(advertise, total, hosts=hosts)
    if ctx.share_password:
        print("提示：/env 会下发数据库口令，仅限同一局域网 / Tailnet 内部使用；"
              "如需更严格请用 --no-share-password 重启 seed。", flush=True)
    _ensure_local_worker(ctx)
    _start_tailscale_keeper(advertise)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _log("种子服务已停止")
    finally:
        server.shutdown()


# --------------------------------------------------------------------------
# up / down：把种子服务放到后台常驻（关掉终端也不影响 B/C/D 加入）
# --------------------------------------------------------------------------

LOG_FILE = ROOT / "集群日志.txt"


def _seed_alive(advertise, timeout=2):
    try:
        raw = json.loads(_http_get(f"http://{advertise}:{SEED_PORT}/health",
                                   timeout=timeout).decode("utf-8"))
        return bool(raw.get("ok"))
    except Exception:
        return False


def _node_stats():
    """从 Redis 心跳读每个节点「现在活着 + 处理了多少单」。

    注册表里的节点是「来过」；心跳键（TTL 120 秒）才是「现在在算」。
    B 睡眠后仍留在注册表里，只按注册表数台数会让人误以为集群是好的。
    返回 {节点名: {"workers": 进程数, "processed": 累计处理数}}；Redis 不可达返回 None。
    """
    try:
        import redis
    except Exception:
        return None
    state = _load_state()
    url = str(state.get("redis_url") or "")
    pw = _url_password(url) or str(state.get("redis_password") or "")
    if not url:
        auth = f":{urllib.parse.quote(pw, safe='')}@" if pw else ""
        url = f"redis://{auth}127.0.0.1:{REDIS_PORT}/0"
    try:
        r = redis.Redis.from_url(url, socket_timeout=3, socket_connect_timeout=3)
        stats = {}
        for k in r.scan_iter(match="poc:node:*", count=200):
            raw = r.get(k)
            if not raw:
                continue
            try:
                info = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
            except Exception:
                continue
            name = str(info.get("node") or "").strip()
            if not name:
                continue
            cur = stats.setdefault(name, {"workers": 0, "processed": 0})
            cur["workers"] += 1
            cur["processed"] += int(info.get("processed") or 0)
        return stats
    except Exception:
        return None


def _live_nodes():
    stats = _node_stats()
    return None if stats is None else set(stats)


def _online_count(advertise, timeout=5):
    """真正在算的节点数（含 A）。连不上返回 None。"""
    try:
        raw = json.loads(_http_get(_seed_api(f"http://{advertise}:{SEED_PORT}", "/nodes"),
                                   timeout=timeout).decode("utf-8"))
        nodes = raw.get("nodes", raw) if isinstance(raw, dict) else {}
    except Exception:
        return None
    live = _live_nodes()
    if live is None:
        return len(nodes) + 1
    return 1 + len([n for n in nodes if n in live])


def _ctx_from_state(state, advertise, hosts):
    """用状态文件重建一份 SeedContext，供「种子已在跑」时刷新本机 Worker。"""
    password = str(state.get("db_password") or "")
    if not password:
        return None
    redis_url = str(state.get("redis_url") or f"redis://{advertise}:{REDIS_PORT}/0")
    try:
        redis_host = urllib.parse.urlparse(redis_url).hostname or ""
    except Exception:
        redis_host = ""
    local_names = set(hosts) | {str(state.get("seed") or ""), "127.0.0.1", "localhost"}
    return SeedContext(
        advertise=advertise, password=password, share_password=True,
        redis_url=redis_url, kafka_brokers="",
        mysql_host=advertise, allow_host=state.get("allow_host") or DEFAULT_ALLOW_HOST,
        backend=state.get("backend") or "redis",
        expect=int(state.get("expect") or 0), hosts=hosts,
        redis_local=redis_host in local_names,
        redis_password=str(state.get("redis_password") or ""),
        token=str(state.get("token") or ""),
    )


def cmd_up(args):
    state = _load_state()
    advertise = args.advertise or state.get("seed") or _advertise_ip()
    # 记录里的地址可能已经失效（换了 Wi-Fi），但种子还在本机 8899 上跑
    alive = _seed_alive(advertise) or _seed_alive("127.0.0.1", timeout=1)
    if alive and not _seed_alive(advertise, timeout=1):
        _log(f"种子服务在本机运行，但记录的地址 {advertise} 已不可达（可能换了网络）")
    if alive:
        _log(f"种子服务已在运行：http://{advertise}:{SEED_PORT}")
        # 顺便校正 A 本机 Worker：地址变了就按当前局域网地址重建，不用手工 down/up
        try:
            state = _load_state()
            hosts_now = _candidate_hosts(advertise)
            ctx = _ctx_from_state(state, advertise, hosts_now)
            if ctx:
                # 新网段要补 MySQL 授权，否则 8899 通了、3306 会 Access denied
                grant_hosts = ([str(state.get("allow_host") or DEFAULT_ALLOW_HOST)]
                               + _lan_grant_hosts(hosts_now))
                _ensure_mysql_account(ctx.password, grant_hosts)
                _ensure_local_worker(ctx)
        except Exception as exc:
            _log(f"检查本机 Worker 失败（不影响其他节点）：{exc}")
        total = int(state.get("expect") or 2)
        want = int(getattr(args, "nodes", 0) or 0)
        online = _online_count(advertise)
        if want:
            want = max(1, min(want, 99))
            if online is not None and want < online:
                _log(f"注意：现在有 {online} 台在跑，改成 {want} 台不会踢掉已加入的机器；"
                     f"要停某台请在那台执行 {CMD} stop")
            _set_expect(want)
            total = want
        _print_invite(advertise, total, online)
        return

    # 先把自己该开的开好，再谈部署；否则后台进程只会把错误写进日志，人看不见
    _ensure_runtime(need_docker=True, need_tailscale=not args.advertise)

    total = args.nodes or _ask_count(int(state.get("expect") or 2))
    total = max(1, min(int(total), 99))
    argv = [sys.executable, str(ROOT / "集群.py"), "seed",
            "--advertise", advertise, "--nodes", str(total)]
    if getattr(args, "db_password", ""):
        argv += ["--db-password", args.db_password]
    if getattr(args, "mysql_host", ""):
        argv += ["--mysql-host", args.mysql_host]
    if getattr(args, "allow_host", "") and args.allow_host != DEFAULT_ALLOW_HOST:
        argv += ["--allow-host", args.allow_host]
    if getattr(args, "redis_url", ""):
        argv += ["--redis-url", args.redis_url]
    if getattr(args, "backend", "redis") != "redis":
        argv += ["--backend", args.backend]
    if getattr(args, "kafka_brokers", ""):
        argv += ["--kafka-brokers", args.kafka_brokers]
    if getattr(args, "no_share_password", False):
        argv += ["--no-share-password"]
    _log(f"后台启动种子服务（{total} 台），日志：{LOG_FILE.name}")
    kw = {}
    if os.name == "nt":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：关掉 PowerShell 也不跟着退
        kw["creationflags"] = 0x00000008 | 0x00000200
    else:
        kw["start_new_session"] = True
    with LOG_FILE.open("ab") as lf:
        lf.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} up =====\n".encode("utf-8"))
        lf.flush()
        proc = subprocess.Popen(argv, cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                stdout=lf, stderr=lf, **kw)

    state = _load_state()
    state["seed_pid"] = proc.pid
    state["expect"] = total
    _save_state(state)

    # 首次要导出 47MB 镜像，等够 3 分钟再判超时
    for _ in range(90):
        if _seed_alive(advertise, timeout=1):
            _log(f"种子服务就绪：http://{advertise}:{SEED_PORT}（PID {proc.pid}，后台常驻）")
            _print_invite(advertise, total)
            return
        if proc.poll() is not None:
            raise RuntimeError(f"后台进程已退出（码 {proc.returncode}），看日志：{LOG_FILE.name}")
        time.sleep(2)
    raise RuntimeError(f"等待种子服务就绪超时，看日志：{LOG_FILE.name}")


def cmd_down(args):
    state = _load_state()
    pid = int(state.get("seed_pid") or 0)
    if pid:
        try:
            if os.name == "nt":
                _run(["taskkill", "/PID", str(pid), "/F"], check=False, capture=True)
            else:
                os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            _log(f"进程 {pid} 已经不在了，清掉记录")
        else:
            _log(f"已停止后台种子服务（PID {pid}）")
    else:
        _log("没有记录后台种子服务的 PID；如果它是在前台窗口启动的，回那个窗口按 Ctrl+C")

    # 本机 Worker 也是这个集群的一部分，一起停，别留下一个连不上服务的空转容器
    if _docker_ok():
        r = _run(["docker", "inspect", "-f", "{{.State.Running}}", CONTAINER],
                 check=False, capture=True, quiet=True)
        if r.returncode == 0 and r.stdout.strip() == "true":
            _run(["docker", "stop", CONTAINER], check=False, capture=True)
            _log(f"已停止本机 Worker 容器 {CONTAINER}")
    state.pop("seed_pid", None)
    _save_state(state)


# --------------------------------------------------------------------------
# install：把 集群 装进 PATH，之后任意目录直接敲 集群（Homebrew 式）
# --------------------------------------------------------------------------

def cmd_install(args):
    if os.name == "nt":
        raise RuntimeError("Windows 没有 ./集群 启动器；在项目目录用 python 集群.py 即可")
    source = ROOT / "集群"
    if not source.exists():
        raise RuntimeError(f"找不到启动器 {source}")

    candidates = []
    if args.dir:
        candidates.append(Path(args.dir).expanduser())
    if os.environ.get("KB_BIN_DIR"):
        candidates.append(Path(os.environ["KB_BIN_DIR"]).expanduser())
    candidates += [Path.home() / ".local" / "bin", Path("/usr/local/bin")]

    target_dir = None
    for d in candidates:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            continue
        if os.access(d, os.W_OK):
            target_dir = d
            break
    if not target_dir:
        raise RuntimeError("没有可写的 PATH 目录；可用 --dir 指定，"
                           f"例如 {CMD} install --dir ~/bin")

    link = target_dir / "集群"
    if link.is_symlink() or link.exists():
        link.unlink()
    os.symlink(str(source), str(link))
    os.chmod(source, 0o755)
    _log(f"已安装：{link} -> {source}")

    path_dirs = os.environ.get("PATH", "").split(os.pathsep)
    if str(target_dir) not in path_dirs:
        _log(f"注意：{target_dir} 不在当前 PATH，请加一行到 ~/.zshrc：")
        _log(f'  export PATH="{target_dir}:$PATH"')
        _log("加完执行 source ~/.zshrc（新开窗口也会自动生效）")
    else:
        _log("之后任意目录直接运行：集群（也支持 集群 status / 集群 down）")
        _log("当前窗口若提示 command not found，执行 hash -r 或新开一个窗口。")


# --------------------------------------------------------------------------
# join：任意机器加入（有 Python 时可用；无 Python 用 /join.ps1 或 /join.sh）
# --------------------------------------------------------------------------

# 集群通信走 Tailnet，必须绕开系统代理（梯子不认识 100.x 的 Tailnet 地址）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "kb-cluster/1.0"})
    with _OPENER.open(req, timeout=timeout) as resp:
        return resp.read()


def _join_token(args=None):
    """CLI 侧令牌：--token > KB_CLUSTER_TOKEN > 状态文件（B 上通常用前两种）。"""
    token = str(getattr(args, "token", "") or "").strip()
    return token or _cluster_token()


def _http_post(url, data, token=""):
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    headers["X-Seed-Token"] = (token or _cluster_token()).strip()
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with _OPENER.open(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _env_from_seed(base, token=""):
    text = _http_get(_seed_api(base, "/env", token)).decode("utf-8")
    out = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _targets_from_env(env):
    """从 /env 里解析出需要在容器内验证的端点：[(kind, host, port)]。"""
    targets = []
    redis_url = str(env.get("KB_DIST_REDIS_URL") or "").strip()
    if redis_url:
        parsed = urllib.parse.urlsplit(
            redis_url if "://" in redis_url else "redis://" + redis_url)
        if parsed.hostname:
            targets.append(("redis", parsed.hostname, parsed.port or 6379))
    backend = str(env.get("KB_DIST_BACKEND") or "redis").strip().lower()
    kafka = str(env.get("KB_DIST_KAFKA_BROKERS") or "").split(",")[0].strip()
    if backend == "kafka" and kafka:
        host, _, port = kafka.rpartition(":")
        targets.append(("kafka", host.strip("[]") or kafka, int(port or 9092)))
    db_host = str(env.get("KB_DB_HOST") or "").strip()
    if db_host:
        targets.append(("mysql", db_host, int(env.get("KB_DB_PORT") or 3306)))
    return targets


def _probe_network(image, targets, netmode):
    """在指定网络模式下跑一次容器出网自检，返回 (是否通过, 输出)。"""
    spec = ",".join(f"{kind}={host}:{port}" for kind, host, port in targets)
    cmd = ["docker", "run", "--rm", "--network", netmode, "--entrypoint", "python",
           "-e", f"KB_PROBE_TARGETS={spec}", "-e", f"KB_PROBE_B64={PROBE_B64}",
           image, "-c", PROBE_CODE]
    r = _run(cmd, check=False, capture=True, quiet=True)
    return r.returncode == 0, ((r.stdout or "") + (r.stderr or "")).strip()


def _probe_host(targets, timeout=4):
    """宿主机侧连通性（用于区分「容器被劫持」和「目标根本不可达」）。"""
    out = []
    for kind, host, port in targets:
        try:
            s = socket.create_connection((host, port), timeout)
            s.close()
            out.append((kind, host, port, True, ""))
        except Exception as exc:
            out.append((kind, host, port, False, f"{type(exc).__name__}: {exc}"))
    return out


def _print_net_fixes():
    _log("  1) A 上的 Redis 与 MySQL 是否在运行：在 A 执行 docker ps")
    _log("  2) A 的防火墙是否放行了本机（只放行某一台的话，其它机器都连不上）：")
    _log("     Windows 管理员: New-NetFirewallRule -DisplayName KB-Cluster-Allow-Tailnet "
         "-Direction Inbound -Protocol TCP -LocalPort 6379,3306 "
         "-RemoteAddress 100.64.0.0/10 -Action Allow")
    _log("     Linux: sudo ufw allow from 100.64.0.0/10 to any port 6379 proto tcp")
    _log("  3) 梯子 TUN/全局模式：给 Tailnet 加直连规则，Clash 示例 "
         "IP-CIDR,100.64.0.0/10,DIRECT（IPv6: fd7a:115c:a1e0::/48）")
    _log("  4) 本机 Docker 不支持 host 网络时，只能靠第 2、3 条解决")


def cmd_join(args):
    if not _docker_ok():
        raise RuntimeError("本机未找到 docker，无法加入计算集群")
    token = _join_token(args)
    if not token:
        raise RuntimeError("缺少集群令牌：用 --token 或 KB_CLUSTER_TOKEN 提供"
                           "（A 上 `集群 invite` 打印的命令里已自带令牌）")
    base = f"http://{args.seed}:{SEED_PORT}"
    _log(f"连接种子节点 {base}")
    if not args.name:
        try:
            info = _http_post(base + "/slot", {"hostname": socket.gethostname()}, token)
            args.name = str(info.get("name") or "")
        except Exception:
            args.name = ""
        if not args.name:
            args.name = socket.gethostname()
        _log(f"本节点名由种子分配：{args.name}")
    env = _env_from_seed(base, token)
    for k in ("KB_IMAGE", "KB_DB_HOST", "KB_DIST_REDIS_URL"):
        if k not in env:
            raise RuntimeError(f"/env 返回异常，缺少 {k}")
    backend = env.get("KB_DIST_BACKEND") or "redis"
    _log(f"集群参数：MySQL={env['KB_DB_HOST']} "
         f"Redis={_mask_url_password(env['KB_DIST_REDIS_URL'])} 队列={backend}")

    r = _run(["docker", "image", "inspect", env["KB_IMAGE"]], check=False, capture=True)
    if r.returncode != 0:
        tmp_tar = ROOT / ".集群_镜像下载.tar"
        _log("从种子节点下载 Worker 镜像（约 47MB）...")
        with urllib.request.urlopen(_seed_api(base, "/image", token), timeout=600) as resp, \
                tmp_tar.open("wb") as f:
            shutil.copyfileobj(resp, f)
        _run(["docker", "load", "-i", str(tmp_tar)])
        tmp_tar.unlink(missing_ok=True)
        _log("镜像已加载")
    else:
        _log("本地已有 Worker 镜像，跳过下载")

    password = args.db_password or os.environ.get("KB_DB_PASSWORD", "") or env.get("KB_DB_PASSWORD", "")
    if not password:
        raise RuntimeError("缺少数据库口令：用 --db-password / KB_DB_PASSWORD 提供，"
                           "或让 seed 不带 --no-share-password 运行")

    # 容器出网自检：梯子的 TUN/全局模式常只放行宿主机，容器流量会被吞掉
    targets = _targets_from_env(env)
    netmode = args.net or "auto"
    if netmode == "auto":
        _log("自检：容器能否访问 Redis / MySQL ...")
        ok, out = _probe_network(env["KB_IMAGE"], targets, "bridge")
        for line in out.splitlines():
            _log(line)
        if ok:
            netmode = "bridge"
            _log("自检通过（bridge 网络）")
        else:
            _log("bridge 网络不通，改用 host 网络重试（可绕过梯子对容器流量的劫持）...")
            ok2, out2 = _probe_network(env["KB_IMAGE"], targets, "host")
            for line in out2.splitlines():
                _log(line)
            if ok2:
                netmode = "host"
                _log("host 网络可用，已自动切换")
            else:
                _log("容器在 bridge 与 host 两种网络下都连不上集群，逐项检查：")
                _print_net_fixes()
                raise RuntimeError("容器无法访问 Redis / MySQL")
    else:
        _log(f"按指定网络模式启动：{netmode}")

    _run(["docker", "rm", "-f", CONTAINER], check=False, capture=True)
    run_env = [
        "-e", f"KB_DB_HOST={env['KB_DB_HOST']}",
        "-e", f"KB_DB_PORT={env.get('KB_DB_PORT', '3306')}",
        "-e", f"KB_DB_USER={env.get('KB_DB_USER', DB_USER)}",
        "-e", f"KB_DB_PASSWORD={password}",
        "-e", f"KB_DB_NAME={env.get('KB_DB_NAME', 'cs')}",
        "-e", f"KB_DIST_BACKEND={backend}",
        "-e", f"KB_DIST_REDIS_URL={env['KB_DIST_REDIS_URL']}",
        "-e", f"KB_DIST_TOPIC={env.get('KB_DIST_TOPIC', 'poc.orders')}",
        "-e", f"KB_DIST_CONSUMER_GROUP={env.get('KB_DIST_CONSUMER_GROUP', 'poc-order-workers')}",
        "-e", f"KB_DIST_NODE_NAME={args.name}",
        "-e", f"KB_DIST_WORKERS={args.workers}",
    ]
    if env.get("KB_DIST_KAFKA_BROKERS"):
        run_env += ["-e", f"KB_DIST_KAFKA_BROKERS={env['KB_DIST_KAFKA_BROKERS']}"]
    _run(["docker", "run", "-d", "--name", CONTAINER, "--restart", "unless-stopped",
          "--network", netmode, *run_env, env["KB_IMAGE"]])
    _log(f"节点 {args.name} 的 Worker 已启动（{args.workers} 进程）")

    time.sleep(6)
    r = _run(["docker", "inspect", "-f", "{{.State.Running}}", CONTAINER],
             check=False, capture=True)
    if r.stdout.strip() != "true":
        logs = _run(["docker", "logs", "--tail", "30", CONTAINER], check=False, capture=True)
        print(logs.stdout or logs.stderr)
        raise RuntimeError("Worker 启动后退出，请检查上方日志")

    try:
        _http_post(base + "/nodes", {"name": args.name, "workers": args.workers,
                                     "hostname": socket.gethostname()}, token)
        _log("节点已注册到种子")
    except Exception as exc:
        _log(f"警告：节点注册失败（不影响 Worker 运行）：{exc}")

    _log("查看日志：docker logs -f " + CONTAINER)


def _tun_summary():
    """列出代理环境变量与疑似 VPN/TUN 网卡，便于定位梯子干扰。"""
    lines = []
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                 "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        val = os.environ.get(name)
        if val:
            lines.append(f"  {name}={val}")
    if not lines:
        lines.append("  未设置代理环境变量")
    tun = []
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=5).stdout
            names = [l.split(":")[0] for l in out.splitlines() if l and not l[0].isspace()]
            tun = [n for n in names if n.startswith(("utun", "tun", "tap", "wg"))]
        elif os.name == "nt":
            out = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=8,
                                 encoding="gbk", errors="replace").stdout
            tun = [l.strip().rstrip(":") for l in out.splitlines()
                   if any(k in l for k in ("Tailscale", "TUN", "Clash", "VPN", "Wintun"))]
        else:
            out = subprocess.run(["ip", "-o", "link"], capture_output=True, text=True,
                                 timeout=5).stdout
            tun = [l.split(":")[1].strip() for l in out.splitlines()
                   if any(k in l for k in ("tun", "tap", "utun", "wg"))]
    except Exception:
        pass
    lines.append("  疑似 VPN/TUN 网卡：" + (", ".join(dict.fromkeys(tun)) if tun else "未发现"))
    return lines


def cmd_doctor(args):
    """诊断本机到集群中间件的连通性：宿主机 / 容器 bridge / 容器 host 三层对比。"""
    if not _docker_ok():
        raise RuntimeError("本机未找到 docker")
    base = f"http://{args.seed}:{SEED_PORT}"
    _log(f"诊断目标：种子 {base}")
    token = _join_token(args)
    if not token:
        raise RuntimeError("缺少集群令牌：用 --token 或 KB_CLUSTER_TOKEN 提供"
                           "（A 上 `集群 invite` 打印的命令里已自带令牌）")
    env = _env_from_seed(base, token)
    image = env.get("KB_IMAGE", IMAGE_NAME)
    if _run(["docker", "image", "inspect", image], check=False, capture=True,
            quiet=True).returncode != 0:
        raise RuntimeError(f"本机没有镜像 {image}，请先执行一次 join（或用 --image 指定）")
    targets = _targets_from_env(env)

    _log("代理与网卡：")
    for line in _tun_summary():
        _log(line)

    _log("宿主机直连（不经容器）：")
    host_res = _probe_host(targets)
    for kind, host, port, ok, err in host_res:
        _log(f"  {'OK  ' if ok else 'FAIL'} {kind:<6} {host}:{port}  {err}".rstrip())

    _log("容器内（bridge 网络）：")
    ok_bridge, out_bridge = _probe_network(image, targets, "bridge")
    for line in out_bridge.splitlines():
        _log(line)
    _log("容器内（host 网络）：")
    ok_host, out_host = _probe_network(image, targets, "host")
    for line in out_host.splitlines():
        _log(line)

    host_ok = all(r[3] for r in host_res)
    if ok_bridge:
        _log("结论：容器出网正常，bridge 网络即可，无需处理。")
        return
    if ok_host and host_ok:
        _log("结论：bridge 不通、host 通 —— 梯子 TUN 劫持了容器流量。")
        _log("      join 会自动切 host 网络；建议再给梯子加直连规则彻底消除。")
    elif host_ok:
        _log("结论：宿主机通、容器两种网络都不通 —— Docker 出网被拦截（TUN/防火墙/MTU）。")
    else:
        _log("结论：宿主机自己都连不上目标 —— 中间件未运行，或对端防火墙未放行本机。")
    _log("修复建议：")
    _print_net_fixes()


def cmd_status(args):
    seed = args.seed or _load_state().get("seed") or _advertise_ip()
    base = f"http://{seed}:{SEED_PORT}"
    try:
        raw = json.loads(_http_get(_seed_api(base, "/nodes", _join_token(args)))
                         .decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise RuntimeError(
                f"种子服务拒绝访问（令牌缺失或不对）：用 --token 或 KB_CLUSTER_TOKEN "
                f"提供 A 上的令牌（在 A 执行 {CMD} invite 可看到带令牌的命令）")
        raise RuntimeError(f"查询种子服务失败（HTTP {exc.code}）：{base}")
    except Exception:
        raise RuntimeError(f"连不上种子服务 {base}：先在 A 上运行 {CMD}（确认服务在跑、网络可达）")
    # 兼容旧格式（直接返回节点字典）
    nodes = raw.get("nodes", raw) if isinstance(raw, dict) else {}
    expect = raw.get("expect", 0) if isinstance(raw, dict) else 0
    stats = _node_stats()                     # None = 查不到心跳（Redis 不可达）
    if stats is None:
        online = len(nodes) + 1
        note = "（心跳不可查，按注册表计）"
    else:
        online = 1 + len([n for n in nodes if n in stats])
        note = ""
    if expect:
        _log(f"在线 {online} / 预期 {expect} 台（含种子 A）{note}")
    else:
        _log(f"在线 {online} 台（含种子 A）{note}")
    _log(f"{'节点':<12} {'进程':<6} {'处理':<6} {'来源IP':<16} {'状态'}")
    a = (stats or {}).get("A")
    if stats is None:
        _log(f"{'A(种子)':<12} {'-':<6} {'-':<6} {seed:<16} 未知")
    elif a:
        _log(f"{'A(种子)':<12} {str(a['workers']):<6} {str(a['processed']):<6} {seed:<16} 运行中")
    else:
        _log(f"{'A(种子)':<12} {'-':<6} {'-':<6} {seed:<16} 本机 Worker 未运行")
    for name, info in sorted(nodes.items()):
        st = (stats or {}).get(name)
        if stats is None:
            state, proc = "未知", "-"
        elif st:
            state, proc = "运行中", str(st["processed"])
        else:
            ts = info.get("joined_at") or 0
            last = time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "-"
            state, proc = f"已掉线（注册于 {last}）", "-"
        workers = st["workers"] if st else info.get("workers", "-")
        _log(f"{name:<12} {str(workers):<6} {proc:<6} {info.get('ip', '-'):<16} {state}")
    if expect and online < expect:
        _log(f"还差 {expect - online} 台（下一个节点名 {_next_slot_name()}）："
             f"把 {CMD} invite 给出的命令发给它执行即可")
    offline = [n for n in sorted(nodes) if stats is not None and n not in stats]
    if offline:
        _log(f"已掉线的机器如果不再用了：{CMD} forget {' '.join(offline)}"
             f"（只清名单，不动正在跑的节点）")

    # Tailnet 上还没加入集群的设备：分清「Tailscale 没连」和「没执行加入命令」
    joined_ips = {str(info.get("ip") or "") for info in nodes.values()}
    peers = [p for p in _tailnet_peers() if p[0] != seed and p[0] not in joined_ips]
    if peers:
        _log("")
        _log("Tailnet 上的其他设备（尚未加入集群）：")
        for ip, host, os_name, online_peer in peers:
            _log(f"  {host:<22} {ip:<16} {os_name:<8} "
                 f"{'在线' if online_peer else '离线'}，尚未加入集群")
        if any(not p[3] for p in peers):
            _log("  「离线」= 这台机器现在不在线（睡眠/关机/没连网）。先唤醒它，")
            _log("  再粘加入命令；命令会自己挑一个通得上的 A 地址（局域网优先）。")


def cmd_invite(args):
    """随时重新打印「发给其他机器的那一条命令」。"""
    state = _load_state()
    advertise = args.advertise or state.get("seed") or _advertise_ip()
    total = int(args.nodes or state.get("expect") or 0)
    if args.nodes:
        total = max(1, min(int(args.nodes), 99))
        _set_expect(total, quiet=True)
        _log(f"已记录：本次共 {total} 台（含本机 A），加机器就把它加到这个数")
        state = _load_state()
    if total <= 0:
        total = _ask_count(2)
        state = _load_state()
        state["expect"] = total
        _save_state(state)
        _log(f"已记录：本次共 {total} 台（含本机 A）")
    online = _online_count(advertise)
    if online is None:
        _log(f"种子服务 http://{advertise}:{SEED_PORT} 当前不可达。"
             f"命令先给你，但对方执行前得让 A 上的服务跑起来：{CMD}")
    if online is not None and online > total:
        total = online
    _print_invite(advertise, total, online)
    # 有预期机器没到、且它 Tailscale 是离线的，直接把话说明白
    if online is not None and online < total:
        offline = [p for p in _tailnet_peers()
                   if p[0] != advertise and p[3].startswith("offline")]
        if offline:
            names = "、".join(p[1] for p in offline)
            _log(f"注意：{names} 的 Tailscale 当前离线。先在它上面打开 Tailscale"
                 f"（托盘图标显示 Connected），再粘贴上面的命令。")


def cmd_middleware(args):
    """查看/启动 A 上的 Redis —— 集群全部共享状态都在这里。"""
    advertise = args.advertise or _advertise_ip()
    redis_password = _ensure_local_redis(advertise)
    _log(f"Redis 地址：redis://:{'***' if redis_password else ''}@{advertise}:{REDIS_PORT}/0")
    _log(f"容器：{REDIS_CONTAINER}（数据卷 {REDIS_VOLUME}，AOF 已开启，已设口令）")
    try:
        import redis as _redis
        r = _redis.Redis(host="127.0.0.1", port=REDIS_PORT, password=redis_password or None,
                         decode_responses=True)
        used = (r.info("memory") or {}).get("used_memory_human", "?")
        _log(f"内存占用 {used}，键总数 {r.dbsize()}")
        try:
            from 分布式.配置 import settings as _dist_settings
            topic = _dist_settings()["topic"]
        except Exception:
            topic = "poc.orders"
        try:
            _log(f"订单队列 {topic} 待处理 {r.xlen(topic)} 条（长度含已处理，正常）")
        except Exception:
            pass
        nodes = set()
        for key in r.scan_iter("poc:node:*", count=200):
            parts = key.split(":")
            if len(parts) >= 3:
                nodes.add(parts[2])
        _log("在线计算节点：" + ("、".join(sorted(nodes)) if nodes else "暂无"))
    except Exception as exc:
        _log(f"（详细状态读取失败：{exc}）")


def cmd_forget(args):
    """把不再使用的机器从名单里摘掉（名字可以重新分配）。

    只改 A 的 集群状态.json，不碰任何正在运行的容器——所以对活着的节点
    也安全，只是它重启后会自动重新注册回来。
    """
    wanted = [str(n).strip() for n in (args.names or []) if str(n).strip()]
    if not wanted:
        raise RuntimeError(f"要摘掉哪台？例如 {CMD} forget C（也可以写 IP 或主机名）")
    state = _load_state()
    nodes = state.get("nodes") or {}
    slots = state.get("slots") or {}
    removed = []
    for raw in wanted:
        key = raw.upper()
        if key not in nodes and key not in slots:
            # 允许按 IP / 主机名指定，省得去查节点名
            for nm in list(slots) + list(nodes):
                info = slots.get(nm) or nodes.get(nm) or {}
                if raw.lower() in (str(info.get("ip") or "").lower(),
                                   str(info.get("hostname") or "").lower()):
                    key = nm
                    break
        if key in nodes or key in slots:
            if key == "A":
                _log("A 是种子节点，不能摘掉（状态都在它上面）")
                continue
            nodes.pop(key, None)
            slots.pop(key, None)
            removed.append(key)
        else:
            _log(f"名单里没有 {raw}（{CMD} status 看现有节点）")
    if not removed:
        return

    state["nodes"] = nodes
    state["slots"] = slots
    expect = int(state.get("expect") or 0)
    if expect:
        state["expect"] = max(1, expect - len(removed))
    _save_state(state)

    live = _node_stats() or {}
    for nm in removed:
        if nm in live:
            _log(f"注意：{nm} 现在还在算。它被摘掉的只是名单记录，容器重启后会自己重新注册；"
                 f"要彻底下线，请在那台执行 {CMD} stop")
    _log(f"已摘掉：{'、'.join(removed)}；名字可再次分配，预期台数 {expect} → "
         f"{state.get('expect')}")


def cmd_stop(args):
    if not _docker_ok():
        raise RuntimeError("未找到 docker")
    _run(["docker", "rm", "-f", CONTAINER], check=False, capture=True)
    _log("本机 Worker 已停止")


def main():
    p = argparse.ArgumentParser(
        description="商城集群工具：A 上直接运行即可（缺什么自己开），并打印其他机器的加入命令")
    sub = p.add_subparsers(dest="cmd")

    def seed_args(sp):
        sp.add_argument("--advertise", default="", help="对外公布的种子 IP（默认自动取 Tailscale 地址）")
        sp.add_argument("--db-password", default="", help="数据库口令；不填则自动生成并复用")
        sp.add_argument("--nodes", type=int, default=0,
                        help="一共几台机器（含本机 A）；不填则交互询问")
        sp.add_argument("--mysql-host", default="", help="MySQL 对外地址，默认同 --advertise")
        sp.add_argument("--allow-host", default=DEFAULT_ALLOW_HOST,
                        help="MySQL 账号允许的来源网段，默认覆盖整个 Tailnet（100 网段）")
        sp.add_argument("--redis-url", default="",
                        help="外部 Redis 地址；不填则在 A 本机启动/复用 Redis（推荐）")
        sp.add_argument("--backend", choices=("redis", "kafka"), default="redis",
                        help="队列后端：redis（默认，无需 Kafka）或 kafka")
        sp.add_argument("--kafka-brokers", default="",
                        help="仅 --backend kafka 时需要，如 100.101.145.17:9092")
        sp.add_argument("--no-share-password", action="store_true",
                        help="不通过 /env 下发口令（节点需自行设置 KB_DB_PASSWORD）")

    sp = sub.add_parser("up", help="后台常驻（默认：直接运行 ./集群 就是它）")
    seed_args(sp)
    sp.set_defaults(func=cmd_up)

    sp = sub.add_parser("seed", help="前台运行种子服务（调试用，Ctrl+C 停）")
    seed_args(sp)
    sp.set_defaults(func=cmd_seed)

    sp = sub.add_parser("invite", help="重新打印发给其他机器的那一条命令")
    sp.add_argument("--advertise", default="", help="种子 IP（默认取 集群状态.json 里记录的）")
    sp.add_argument("--nodes", type=int, default=0, help="一共几台机器（含 A）")
    sp.set_defaults(func=cmd_invite)

    sp = sub.add_parser("down", help="停止种子服务与本机 Worker")
    sp.set_defaults(func=cmd_down)

    sp = sub.add_parser("install", help="装到 PATH，之后任意目录直接运行 集群")
    sp.add_argument("--dir", default="", help="安装目录（默认 ~/.local/bin）")
    sp.set_defaults(func=cmd_install)

    sp = sub.add_parser("join", help="加入集群（本机有 Python 时使用）")
    sp.add_argument("--seed", required=True, help="种子节点 IP")
    sp.add_argument("--token", default="", help="集群令牌；不填则取 KB_CLUSTER_TOKEN")
    sp.add_argument("--name", default="", help="本节点名称，如 B / C / D（默认取主机名）")
    sp.add_argument("--db-password", default="", help="数据库口令（可省略，由 seed 下发）")
    sp.add_argument("--workers", type=int, default=4, help="Worker 进程数，默认 4")
    sp.add_argument("--net", choices=("auto", "bridge", "host"), default="auto",
                    help="容器网络模式；auto 表示自检失败时自动切 host（绕过梯子劫持）")
    sp.set_defaults(func=cmd_join)

    sp = sub.add_parser("doctor", help="诊断本机到 Redis/MySQL 的连通性")
    sp.add_argument("--seed", default="", help="种子节点 IP（默认取 集群状态.json 里记录的）")
    sp.add_argument("--token", default="", help="集群令牌；不填则取 KB_CLUSTER_TOKEN")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("status", help="查看集群节点")
    sp.add_argument("--seed", default="", help="种子节点 IP（默认取 集群状态.json 里记录的）")
    sp.add_argument("--token", default="", help="集群令牌；不填则取 KB_CLUSTER_TOKEN")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("middleware", help="查看/启动 A 上的 Redis（集群状态存储）")
    sp.add_argument("--advertise", default="", help="对外公布的地址（默认自动取 Tailscale 地址）")
    sp.set_defaults(func=cmd_middleware)

    sp = sub.add_parser("stop", help="停止本机 Worker")
    sp.set_defaults(func=cmd_stop)

    sp = sub.add_parser("forget", help="把不再用的机器从名单里摘掉（名字可重新分配）")
    sp.add_argument("names", nargs="*", help="节点名 / IP / 主机名，可写多个")
    sp.set_defaults(func=cmd_forget)

    argv = sys.argv[1:]
    known = {"seed", "invite", "up", "down", "install", "join", "doctor", "status",
             "middleware", "stop", "forget"}
    if len(argv) == 1 and argv[0].isdigit():
        # ./集群 3 = ./集群 --nodes 3：最短写法
        argv = ["up", "--nodes", argv[0]]
    if not argv:
        # 直接运行 = 后台常驻部署（Homebrew 式：一条命令，不用记 up）
        argv = ["up"]
    elif argv[0] not in known and argv[0] not in ("-h", "--help"):
        # 只给参数不给子命令时，同样走 up，参数原样透传
        argv = ["up"] + argv
    args = p.parse_args(argv)
    if getattr(args, "name", None) == "":
        args.name = ""
    try:
        args.func(args)
    except Exception as exc:
        _log("错误：" + str(exc))
        sys.exit(1)


if __name__ == "__main__":
    main()
