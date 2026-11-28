#!/usr/bin/env python3
"""商城集群节点管理工具：让任意指定机器一键加入订单计算集群。

设计目标：把 A/B 双方繁琐的手动步骤压缩成各一条命令。

A（种子节点，只需跑一次）:
    python 集群.py seed --advertise 100.120.133.27 --db-password <口令>
    # 启动后对外提供：集群配置 / Worker 镜像 / 节点注册与查询
    # 并自动创建 B 机器需要的 MySQL 账号（幂等）

任意机器（B / C / D ...，想加几台加几台）:
    python 集群.py join --seed 100.120.133.27 --name B --db-password <口令>

运维:
    python 集群.py status --seed 100.120.133.27   # 查看在线计算节点
    python 集群.py stop                            # 停止本机 Worker

原理:
    - seed 是纯 HTTP 服务（标准库实现，无第三方依赖），端口 8899。
    - join 从 seed 拉取配置与镜像 tar，docker load 后按 Host 网络启动 Worker。
    - 每个 Worker 用同一 Kafka 消费组按分区分摊；Redis SET NX 抢占锁防重复落库。
    - 节点心跳写 Redis，status 通过 seed 查询在线节点。

安全:
    - 口令只通过命令行/环境变量传入，不写进镜像、配置或交付文件。
    - seed 服务仅供 Tailnet 内部使用，不要暴露到公网。
"""
import argparse
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "集群状态.json"
IMAGE_TAR = ROOT / "B节点计算交付包" / "Worker镜像.tar"
SEED_PORT = int(os.environ.get("KB_CLUSTER_PORT", "8899"))
CONTAINER = "kb-order-worker"

# seed 对外发布的配置（不含任何口令）
PUBLIC_CONFIG = {
    "redis_url": "redis://100.101.145.17:6379/0",
    "kafka_brokers": "100.101.145.17:9092",
    "mysql_host": "100.120.133.27",
    "mysql_port": 3306,
    "mysql_user": "poc_worker",
    "mysql_db": "cs",
    "topic": "poc.orders",
    "consumer_group": "poc-order-workers",
    "image": "kb-order-worker:latest",
}


def _log(msg):
    print(f"[集群] {msg}", flush=True)


def _run(cmd, check=True, capture=False):
    _log("$ " + " ".join(str(x) for x in cmd))
    r = subprocess.run([str(x) for x in cmd], check=False,
                       capture_output=capture, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"命令失败（退出码 {r.returncode}）：{' '.join(str(x) for x in cmd)}")
    return r


def _docker_ok():
    return shutil.which("docker") is not None


def _load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(data):
    STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------
# seed：种子节点服务
# --------------------------------------------------------------------------

def _create_mysql_account(db_password):
    """幂等创建 B/C/D 机器使用的 MySQL 账号。"""
    sql_file = ROOT / "分布式" / "A节点_创建B计算账号.sql"
    if not sql_file.exists():
        _log(f"警告：未找到 {sql_file}，跳过账号创建")
        return
    content = sql_file.read_text(encoding="utf-8").replace("PASSWORD_HERE", db_password)
    tmp = ROOT / ".集群_临时账号.sql"
    tmp.write_text(content, encoding="utf-8")
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        db = cfg.get("database", {})
        cmd = ["mysql", f"-h{db.get('host', '127.0.0.1')}",
               f"-u{db.get('user', 'root')}", f"-p{db.get('password', '')}"]
        _run(cmd + ["-e", f"source {tmp}"], check=True)
        _log("MySQL 计算账号已就绪")
    finally:
        tmp.unlink(missing_ok=True)


def _ensure_image():
    """确保 Worker 镜像存在；不存在则构建。"""
    if not _docker_ok():
        raise RuntimeError("未找到 docker，无法构建/加载 Worker 镜像")
    r = _run(["docker", "image", "inspect", PUBLIC_CONFIG["image"]], check=False, capture=True)
    if r.returncode == 0:
        _log("Worker 镜像已存在")
        return
    _log("Worker 镜像不存在，开始构建")
    build = ROOT / "分布式" / "构建Worker镜像.sh"
    if not build.exists():
        raise RuntimeError(f"未找到构建脚本 {build}")
    _run(["sh", str(build)])


class _SeedHandler(http.server.BaseHTTPRequestHandler):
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

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send(200, {"ok": True, "role": "seed"})
        elif path == "/config":
            self._send(200, PUBLIC_CONFIG)
        elif path == "/image":
            if not IMAGE_TAR.exists():
                self._send(404, {"error": "镜像文件不存在，请先在 A 执行导出"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(IMAGE_TAR.stat().st_size))
            self.end_headers()
            with IMAGE_TAR.open("rb") as f:
                shutil.copyfileobj(f, self.wfile)
        elif path == "/nodes":
            self._send(200, _load_state().get("nodes", {}))
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/nodes":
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
            _log(f"节点 {name} 已注册（{info['ip']}）")
            self._send(200, {"ok": True, "name": name})
        else:
            self._send(404, {"error": "not found"})


def cmd_seed(args):
    if not _docker_ok():
        raise RuntimeError("seed 节点需要 docker 以构建 Worker 镜像")
    _ensure_image()
    # 导出镜像供 join 拉取
    IMAGE_TAR.parent.mkdir(parents=True, exist_ok=True)
    _run(["docker", "save", PUBLIC_CONFIG["image"], "-o", str(IMAGE_TAR)])
    if args.db_password:
        _create_mysql_account(args.db_password)

    state = _load_state()
    state["seed"] = args.advertise
    state["updated_at"] = int(time.time())
    _save_state(state)

    server = http.server.ThreadingHTTPServer(("0.0.0.0", SEED_PORT), _SeedHandler)
    _log(f"种子服务已启动：http://{args.advertise}:{SEED_PORT}")
    _log("对外提供 /config /image /nodes；仅用于 Tailnet 内部")
    _log("按 Ctrl+C 停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()


# --------------------------------------------------------------------------
# join：任意机器加入集群
# --------------------------------------------------------------------------

def _http_get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "kb-cluster/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_post(url, data):
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cmd_join(args):
    if not _docker_ok():
        raise RuntimeError("本机未找到 docker，无法加入计算集群")
    base = f"http://{args.seed}:{SEED_PORT}"
    _log(f"连接种子节点 {base}")
    cfg = json.loads(_http_get(base + "/config").decode("utf-8"))
    _log("已获取集群配置：" + ", ".join(f"{k}={v}" for k, v in cfg.items() if "password" not in k))

    # 下载镜像（若本地无）
    r = _run(["docker", "image", "inspect", cfg["image"]], check=False, capture=True)
    if r.returncode != 0:
        tmp_tar = ROOT / ".集群_镜像下载.tar"
        _log("从种子节点下载 Worker 镜像（约 47MB）...")
        with urllib.request.urlopen(base + "/image", timeout=300) as resp, tmp_tar.open("wb") as f:
            shutil.copyfileobj(resp, f)
        _run(["docker", "load", "-i", str(tmp_tar)])
        tmp_tar.unlink(missing_ok=True)
        _log("镜像已加载")
    else:
        _log("本地已有 Worker 镜像，跳过下载")

    password = args.db_password or os.environ.get("KB_DB_PASSWORD", "")
    if not password:
        raise RuntimeError("请通过 --db-password 或 KB_DB_PASSWORD 提供数据库口令")

    # 停掉旧容器（幂等重入）
    _run(["docker", "rm", "-f", CONTAINER], check=False)

    env = [
        "-e", f"KB_DB_HOST={cfg['mysql_host']}",
        "-e", f"KB_DB_PORT={cfg['mysql_port']}",
        "-e", f"KB_DB_USER={cfg['mysql_user']}",
        "-e", f"KB_DB_PASSWORD={password}",
        "-e", f"KB_DB_NAME={cfg['mysql_db']}",
        "-e", f"KB_DIST_REDIS_URL={cfg['redis_url']}",
        "-e", f"KB_DIST_KAFKA_BROKERS={cfg['kafka_brokers']}",
        "-e", f"KB_DIST_TOPIC={cfg['topic']}",
        "-e", f"KB_DIST_CONSUMER_GROUP={cfg['consumer_group']}",
        "-e", f"KB_DIST_NODE_NAME={args.name}",
        "-e", f"KB_DIST_WORKERS={args.workers}",
    ]
    _run(["docker", "run", "-d", "--name", CONTAINER, "--network", "host",
          "--restart", "unless-stopped", *env, cfg["image"]])
    _log(f"节点 {args.name} 的 Worker 已启动（{args.workers} 进程）")

    try:
        _http_post(base + "/nodes", {
            "name": args.name,
            "workers": args.workers,
            "hostname": socket.gethostname(),
        })
        _log("节点已注册到种子")
    except Exception as exc:
        _log(f"警告：节点注册失败（不影响 Worker 运行）：{exc}")

    _log("查看日志：docker logs -f " + CONTAINER)


def cmd_status(args):
    base = f"http://{args.seed}:{SEED_PORT}"
    nodes = json.loads(_http_get(base + "/nodes").decode("utf-8"))
    if not nodes:
        _log("暂无已注册节点")
        return
    _log(f"{'节点':<12} {'进程数':<8} {'来源IP':<16} {'注册时间'}")
    for name, info in sorted(nodes.items()):
        ts = info.get("joined_at") or 0
        stamp = time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "-"
        _log(f"{name:<12} {str(info.get('workers', '-')):<8} {info.get('ip', '-'):<16} {stamp}")


def cmd_stop(args):
    if not _docker_ok():
        raise RuntimeError("未找到 docker")
    _run(["docker", "rm", "-f", CONTAINER], check=False)
    _log("本机 Worker 已停止")


def main():
    p = argparse.ArgumentParser(description="商城集群节点管理工具")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("seed", help="启动种子节点服务（A 运行一次）")
    sp.add_argument("--advertise", default="100.120.133.27", help="对外公布的种子 IP")
    sp.add_argument("--db-password", default="", help="用于创建 MySQL 计算账号的口令")
    sp.set_defaults(func=cmd_seed)

    sp = sub.add_parser("join", help="加入集群（任意机器运行）")
    sp.add_argument("--seed", required=True, help="种子节点 IP")
    sp.add_argument("--name", required=True, help="本节点名称，如 B / C / D")
    sp.add_argument("--db-password", default="", help="数据库口令（或用 KB_DB_PASSWORD）")
    sp.add_argument("--workers", type=int, default=4, help="Worker 进程数")
    sp.set_defaults(func=cmd_join)

    sp = sub.add_parser("status", help="查看集群节点")
    sp.add_argument("--seed", required=True, help="种子节点 IP")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("stop", help="停止本机 Worker")
    sp.set_defaults(func=cmd_stop)

    args = p.parse_args()
    try:
        args.func(args)
    except Exception as exc:
        _log("错误：" + str(exc))
        sys.exit(1)


if __name__ == "__main__":
    main()
