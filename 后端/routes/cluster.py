"""集群数据接口：/api/platform/cluster

平台管理员查看「整个集群现在是什么样」的唯一入口。数据全部来自集群共享状态
（A 上的 Redis + MySQL），所以不管请求落到哪台机器，看到的都是同一份：

    nodes     计算节点：谁在算、开了几个进程、累计处理多少单、最后心跳多久前
    queue     订单队列：Stream 长度、消费组待确认、各消费者积压、最老消息闲置时长
    requests  异步下单请求：queued / processing / done / failed 计数与最近明细
    stock     Redis 实时库存 vs MySQL 账面库存、正在预占的数量
    orders    订单汇总（总数 / 今日 / 金额 / 状态分布 / 最近单据）
    config    种子地址、Redis、MySQL、预期台数等（口令一律脱敏）

接口分为两类：

    只读：GET /api/platform/cluster     看节点、队列、请求、库存对照、订单、配置
    管理：GET  /api/platform/cluster/join      生成加入命令（Windows / macOS）
          POST /api/platform/cluster/expect    改预期台数（等价 ./集群 3）
          POST /api/platform/cluster/forget    从名单移除某台（等价 ./集群 forget C）
          POST /api/platform/cluster/start     启动 A 的种子服务 + 本机 Worker
          POST /api/platform/cluster/stop      停止 A 的种子服务 + 本机 Worker
          POST /api/platform/cluster/restart   先停再起

只读部分任一块失败只影响该块，其它数据照常返回，失败原因统一放在 errors 里。
管理动作只动 A 本机（状态文件 / 种子进程 / Worker 容器），不会远程停止 B/C/D。
"""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

from flask import Blueprint, jsonify, request

from 公共.admin_auth import verify_token

bp = Blueprint("platform_cluster", __name__, url_prefix="/api/platform/cluster")

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATE_FILE = os.path.join(ROOT_DIR, "集群状态.json")
SEED_PORT = 8899
# 心跳键 TTL 是 120 秒；超过这个时间还没刷新，就认为进程已经不是「现在在算」
HEARTBEAT_FRESH_SECONDS = 150
# 单次请求最多扫多少个键，避免压测后 Redis 里几万个键把页面拖死
MAX_STATUS_KEYS = 3000
MAX_RESERVATION_KEYS = 500
MAX_STOCK_KEYS = 2000

CLUSTER_SCRIPT = os.path.join(ROOT_DIR, "集群.py")
CLUSTER_LOG = os.path.join(ROOT_DIR, "集群日志.txt")
WORKER_CONTAINER = "kb-order-worker"

# 集群管理动作是个别执行的：同一时刻只允许一次「启动」，避免连点起两个种子进程
_START_LOCK = threading.Lock()
_START_STATE = {"proc": None, "at": 0.0}
_STATE_LOCK = threading.Lock()
_CLUSTER_MOD = None


def _token_from_request():
    """仅从请求头读取令牌，禁止 ?token= 出现在 URL 中以防日志/Referer 泄露。"""
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("X-Platform-Token") or "").strip()


def _require_admin():
    if not verify_token(_token_from_request()):
        return jsonify({"ok": False, "error": "请先登录平台管理员账号", "code": "NO_AUTH"}), 401
    return None


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _load_state():
    """读 A 上的集群状态文件（注册表 / 预期台数 / 种子地址）。不存在返回空 dict。"""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _safe_url(url):
    """redis://:密码@host 这类地址在页面上必须脱敏。"""
    text = str(url or "")
    return re.sub(r"//([^:/@]*):([^@]*)@", r"//\1:***@", text)


def _dist_settings():
    try:
        from 分布式.配置 import settings
        return settings()
    except Exception:
        return {"redis_url": "redis://127.0.0.1:6379/0", "backend": "redis",
                "topic": "poc.orders", "consumer_group": "poc-order-workers"}


def _redis_client(url):
    """连接集群 Redis。连不上直接抛异常，由调用方降级。"""
    import redis
    client = redis.Redis.from_url(
        url, decode_responses=True,
        socket_connect_timeout=1.5, socket_timeout=1.5,
    )
    client.ping()
    return client


def _seed_snapshot():
    """向本机种子服务要一份最新注册表（1 秒超时）。

    平台后端和种子服务都在 A 上，正常情况是通的。没起种子不算错误
    （很多人只起后端看数据），返回 None 由上层标成「种子服务未运行」。
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{SEED_PORT}/nodes"
    try:
        with opener.open(url, timeout=1.2) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return None


def _fmt_ts(ts):
    try:
        ts = int(ts or 0)
    except (TypeError, ValueError):
        return ""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else ""


# ---------------------------------------------------------------------------
# 管理动作：改台数 / 启停集群 / 生成加入命令
#
# 页面上的按钮最终都落到这几个函数，行为与 集群.py 的命令行子命令一致：
# 只改 A 的 集群状态.json（原子写）、只启停 A 本机的种子与 Worker，
# 不试图远程停止 B/C/D —— 那些机器本来就可以直接关机。
# ---------------------------------------------------------------------------

def _cluster_module():
    """按需导入项目根目录的 集群.py，复用它的地址探测与命令生成。"""
    global _CLUSTER_MOD
    if _CLUSTER_MOD is not None:
        return _CLUSTER_MOD
    if ROOT_DIR not in sys.path:
        sys.path.insert(0, ROOT_DIR)
    import importlib
    _CLUSTER_MOD = importlib.import_module("集群")
    return _CLUSTER_MOD


def _save_state(data):
    """原子写状态文件，避免种子服务恰好在这时读到半个 JSON。"""
    with _STATE_LOCK:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)


def _live_heartbeats():
    """当前有心跳的节点 {名字: 最后上报时间}，读不到 Redis 就返回空。"""
    cfg = _dist_settings()
    state = _load_state()
    urls = []
    for url in (os.environ.get("KB_DIST_REDIS_URL"), cfg.get("redis_url"), state.get("redis_url")):
        url = str(url or "").strip()
        if url and url not in urls:
            urls.append(url)
    for url in urls:
        try:
            r = _redis_client(url)
        except Exception:
            continue
        try:
            names = {}
            keys = list(r.scan_iter(match="poc:node:*", count=200))
            for raw in (r.mget(keys) if keys else []):
                if not raw:
                    continue
                try:
                    info = json.loads(raw)
                except Exception:
                    continue
                name = str(info.get("node") or "").strip()
                if name:
                    names[name] = int(info.get("updated_at") or 0)
            return names
        except Exception:
            continue
    return {}


def _spawn_up(expect):
    """后台拉起 `集群.py up --nodes N`（独立会话，管理页关了也不影响）。"""
    argv = [sys.executable, CLUSTER_SCRIPT, "up", "--nodes", str(expect)]
    kw = {"cwd": ROOT_DIR, "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200
    else:
        kw["start_new_session"] = True
    with open(CLUSTER_LOG, "ab") as lf:
        lf.write(("\n===== %s 管理页启动 =====\n"
                  % time.strftime("%Y-%m-%d %H:%M:%S")).encode("utf-8"))
        lf.flush()
        return subprocess.Popen(argv, stdout=lf, stderr=lf, **kw)


def _start_cluster(expect):
    if _seed_snapshot() is not None:
        return {"started": False, "seed_ok": True,
                "message": "集群服务已经在运行，不用重复启动"}
    with _START_LOCK:
        proc = _START_STATE.get("proc")
        if proc is not None and proc.poll() is None and time.time() - _START_STATE["at"] < 180:
            return {"started": True, "pid": proc.pid,
                    "message": "上一次启动还在进行中，请稍候…"}
        proc = _spawn_up(expect)
        _START_STATE["proc"] = proc
        _START_STATE["at"] = time.time()
    return {"started": True, "pid": proc.pid,
            "message": "已提交后台启动（首次可能要建镜像，约 1–3 分钟），页面会自动刷新"}


def _pid_is_local_seed(pid):
    """确认这个 PID 确实是本机的种子进程，避免后端跑在 B 上时误杀同号进程。"""
    try:
        if os.name == "nt":
            r = subprocess.run(["wmic", "process", "where", f"ProcessId={pid}",
                                "get", "CommandLine", "/value"],
                               capture_output=True, text=True, timeout=8)
            text = r.stdout or ""
        else:
            r = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                               capture_output=True, text=True, timeout=8)
            text = r.stdout or ""
        return "集群.py" in text and "seed" in text
    except Exception:
        return True   # 查不到进程信息时不拦，保持和命令行一致的行为


def _stop_cluster():
    """停掉 A 上的种子服务与本机 Worker；B/C/D 不受影响。"""
    stopped, notes = [], []
    state = _load_state()
    pid = int(state.get("seed_pid") or 0)
    if pid and not _pid_is_local_seed(pid):
        notes.append(f"PID {pid} 不是本机的种子进程（后端可能不在 A 上），已跳过；"
                     f"请到 A 上操作")
        pid = 0
    if pid:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                               capture_output=True, timeout=10)
            else:
                os.kill(pid, signal.SIGTERM)
            stopped.append(f"种子服务（PID {pid}）")
        except ProcessLookupError:
            notes.append(f"种子进程 {pid} 已经不在了，已清掉记录")
        except Exception as exc:
            notes.append(f"停止种子进程失败：{exc}")
        state.pop("seed_pid", None)
        _save_state(state)
    else:
        notes.append("没有记录到后台种子服务 PID；如果它是在终端前台跑的，请回那个窗口按 Ctrl+C")

    try:
        r = subprocess.run(["docker", "stop", WORKER_CONTAINER],
                           capture_output=True, timeout=30)
        if r.returncode == 0:
            stopped.append("本机 Worker 容器")
    except Exception as exc:
        notes.append(f"停止本机 Worker 失败：{exc}")
    return stopped, notes


# ---------------------------------------------------------------------------
# 处理速率：两次采样之间的增量（只在本进程内有效）
# ---------------------------------------------------------------------------
_RATE = {"at": 0.0, "processed": 0, "per_min": None}


def _rate_of(total_processed):
    now = time.time()
    prev_at, prev_total = _RATE["at"], _RATE["processed"]
    per_min = _RATE["per_min"]
    if prev_at and total_processed >= prev_total and now > prev_at + 0.5:
        per_min = round((total_processed - prev_total) * 60.0 / (now - prev_at), 1)
    _RATE["at"], _RATE["processed"], _RATE["per_min"] = now, total_processed, per_min
    return per_min


# ---------------------------------------------------------------------------
# 节点
# ---------------------------------------------------------------------------

def _collect_nodes(r, state, seed, errors, redis_local=False):
    """合并三份来源：Redis 心跳（现在在算）、注册表（来过）、种子服务（最新）。"""
    stats = {}
    if r is not None:
        try:
            keys = list(r.scan_iter(match="poc:node:*", count=300))
            values = r.mget(keys) if keys else []
            for key, raw in zip(keys, values):
                if not raw:
                    continue
                try:
                    info = json.loads(raw)
                except Exception:
                    continue
                name = str(info.get("node") or "").strip()
                if not name:
                    continue
                item = stats.setdefault(name, {"workers": 0, "processed": 0, "last_seen": 0})
                item["workers"] += 1
                item["processed"] += int(info.get("processed") or 0)
                item["last_seen"] = max(item["last_seen"], int(info.get("updated_at") or 0))
        except Exception as exc:
            errors.append(f"节点心跳读取失败：{exc}")

    registered = {}
    for source in (state.get("nodes") or {}, seed.get("nodes") or {}):
        if isinstance(source, dict):
            for name, info in source.items():
                if isinstance(info, dict):
                    registered.setdefault(str(name), {}).update(info)
    slots = {}
    for source in (state.get("slots") or {}, seed.get("slots") or {}):
        if isinstance(source, dict):
            slots.update({str(k): v for k, v in source.items() if isinstance(v, dict)})

    seed_ip = str(state.get("seed") or seed.get("seed") or "")
    names = sorted(set(stats) | set(registered) | {"A"})
    rows = []
    now = int(time.time())
    for name in names:
        live = stats.get(name)
        reg = registered.get(name) or {}
        slot = slots.get(name) or {}
        online = bool(live and now - int(live["last_seen"] or 0) <= HEARTBEAT_FRESH_SECONDS)
        if name == "A":
            role = "种子（A）"
            # A 的心跳可能没有（只起 Redis/后端、没起 Worker）。
            # 种子服务可达、或 Redis 就在本机，都说明 A 还活着。
            online = bool(live) or bool(seed) or redis_local
            note = "" if live else "种子在线，本机 Worker 未运行"
        else:
            role = f"计算节点（{name}）"
            note = "" if live else ("已掉线" if reg else "尚未上报心跳")
        rows.append({
            "name": name,
            "role": role,
            "online": online,
            "workers": int(live["workers"]) if live else 0,
            "processed": int(live["processed"]) if live else 0,
            "last_seen": int(live["last_seen"]) if live else 0,
            "last_seen_text": _fmt_ts(live["last_seen"]) if live else "",
            "ip": reg.get("ip") or slot.get("ip") or (seed_ip if name == "A" else ""),
            "hostname": reg.get("hostname") or slot.get("hostname")
                        or (socket.gethostname() if name == "A" else ""),
            "joined_at": int(reg.get("joined_at") or slot.get("at") or 0),
            "note": note,
        })

    total_processed = sum(row["processed"] for row in rows)
    summary = {
        "online": len([row for row in rows if row["online"]]),
        "expected": int(seed.get("expect") or state.get("expect") or 0),
        "workers": sum(row["workers"] for row in rows),
        "processed": total_processed,
        "rate_per_min": _rate_of(total_processed),
    }
    return rows, summary


# ---------------------------------------------------------------------------
# 队列
# ---------------------------------------------------------------------------

def _collect_queue(r, errors):
    cfg = _dist_settings()
    stream = str(cfg.get("topic") or "poc.orders")
    group = str(cfg.get("consumer_group") or "poc-order-workers")
    out = {
        "ok": r is not None,
        "backend": str(cfg.get("backend") or "redis"),
        "stream": stream,
        "group": group,
        "exists": False,
        "length": 0,
        "pending": 0,
        "lag": None,
        "oldest_pending_idle_ms": 0,
        "consumers": [],
    }
    if r is None:
        return out
    try:
        out["length"] = int(r.xlen(stream))
        out["exists"] = bool(r.exists(stream))
    except Exception as exc:
        errors.append(f"队列长度读取失败：{exc}")
        return out
    if not out["exists"]:
        return out

    try:
        groups = r.xinfo_groups(stream) or []
        for g in groups:
            if str(g.get("name")) != group:
                continue
            out["pending"] = int(g.get("pending") or 0)
            lag = g.get("lag")
            out["lag"] = int(lag) if isinstance(lag, (int, float)) else None
            break
    except Exception as exc:
        errors.append(f"消费组状态读取失败：{exc}")

    try:
        for c in r.xinfo_consumers(stream, group) or []:
            out["consumers"].append({
                "name": str(c.get("name") or ""),
                "pending": int(c.get("pending") or 0),
                "idle_ms": int(c.get("idle") or 0),
                "inactive_ms": int(c.get("inactive") or 0) if c.get("inactive") is not None else None,
            })
    except Exception as exc:
        if "NOGROUP" not in str(exc).upper():
            errors.append(f"消费者列表读取失败：{exc}")

    try:
        oldest = r.xpending_range(stream, group, min="-", max="+", count=1) or []
        if oldest:
            out["oldest_pending_idle_ms"] = int(oldest[0].get("time_since_delivered") or 0)
            out["oldest_pending_id"] = str(oldest[0].get("message_id") or "")
            out["oldest_pending_consumer"] = str(oldest[0].get("consumer") or "")
    except Exception:
        pass
    return out


# ---------------------------------------------------------------------------
# 异步请求状态
# ---------------------------------------------------------------------------

def _collect_requests(r, limit, errors):
    out = {
        "ok": r is not None,
        "counts": {"queued": 0, "processing": 0, "done": 0, "failed": 0, "other": 0},
        "scanned": 0,
        "truncated": False,
        "items": [],
    }
    if r is None:
        return out
    keys = []
    try:
        for key in r.scan_iter(match="poc:status:*", count=500):
            keys.append(key)
            if len(keys) >= MAX_STATUS_KEYS:
                out["truncated"] = True
                break
        out["scanned"] = len(keys)
        if not keys:
            return out
        pipe = r.pipeline(transaction=False)
        for key in keys:
            pipe.hgetall(key)
        rows = pipe.execute()
    except Exception as exc:
        errors.append(f"异步请求状态读取失败：{exc}")
        return out

    items = []
    for key, raw in zip(keys, rows or []):
        if not raw:
            continue
        status = str(raw.get("status") or "unknown")
        bucket = status if status in out["counts"] else "other"
        out["counts"][bucket] += 1
        order_ids = raw.get("order_ids")
        if order_ids:
            try:
                order_ids = json.loads(order_ids)
            except Exception:
                pass
        items.append({
            "request_id": str(raw.get("request_id") or key.split(":", 2)[-1]),
            "status": status,
            "user_id": str(raw.get("user_id") or ""),
            "item_count": raw.get("item_count"),
            "order_ids": order_ids if isinstance(order_ids, list) else ([order_ids] if order_ids else []),
            "message": str(raw.get("message") or raw.get("error") or ""),
            "updated_at": int(raw.get("updated_at") or 0),
            "updated_at_text": _fmt_ts(raw.get("updated_at")),
        })
    items.sort(key=lambda x: x["updated_at"], reverse=True)
    out["items"] = items[:limit]
    return out


# ---------------------------------------------------------------------------
# 库存（Redis 实时值 vs MySQL 账面）
# ---------------------------------------------------------------------------

def _collect_stock(r, limit, errors):
    out = {"ok": True, "items": [], "total": 0, "truncated": False,
           "redis_ok": r is not None, "mysql_ok": True}
    mysql_rows = {}
    try:
        from 公共.inventory import stock_rows
        index = stock_rows()
        for pid_rows in (index or {}).values():
            for sku_id, row in (pid_rows or {}).items():
                mysql_rows[str(sku_id)] = row
    except Exception as exc:
        out["mysql_ok"] = False
        errors.append(f"MySQL 库存表读取失败：{exc}")

    redis_stock = {}
    reserved = {}
    if r is not None:
        try:
            keys = []
            for key in r.scan_iter(match="poc:stock:*", count=500):
                keys.append(key)
                if len(keys) >= MAX_STOCK_KEYS:
                    break
            if keys:
                values = r.mget(keys)
                for key, value in zip(keys, values):
                    redis_stock[key.split(":", 2)[-1]] = int(value or 0)
        except Exception as exc:
            out["redis_ok"] = False
            errors.append(f"Redis 实时库存读取失败：{exc}")
        try:
            resv_keys = []
            for key in r.scan_iter(match="poc:resv:*", count=300):
                resv_keys.append(key)
                if len(resv_keys) >= MAX_RESERVATION_KEYS:
                    out["truncated"] = True
                    break
            if resv_keys:
                pipe = r.pipeline(transaction=False)
                for key in resv_keys:
                    pipe.hgetall(key)
                for raw in pipe.execute() or []:
                    for sku_id, qty in (raw or {}).items():
                        reserved[str(sku_id)] = reserved.get(str(sku_id), 0) + int(qty or 0)
        except Exception as exc:
            errors.append(f"库存预占读取失败：{exc}")

    items = []
    for sku_id in set(mysql_rows) | set(redis_stock):
        row = mysql_rows.get(sku_id) or {}
        items.append({
            "sku_id": sku_id,
            "sku_name": row.get("sku_name") or "",
            "product_id": str(row.get("product_id") or ""),
            "mysql_stock": int(row.get("stock") or 0),
            "mysql_locked": int(row.get("locked") or 0),
            "sold": int(row.get("sold") or 0),
            "redis_stock": redis_stock.get(sku_id),
            "reserved": reserved.get(sku_id, 0),
        })
    items.sort(key=lambda x: (x["sku_name"], x["sku_id"]))
    out["total"] = len(items)
    out["items"] = items[:limit]
    return out


# ---------------------------------------------------------------------------
# 订单（MySQL）
# ---------------------------------------------------------------------------

def _collect_orders(limit, errors):
    out = {"ok": True, "total": 0, "today": 0, "amount": 0.0,
           "unpaid": 0, "status_counts": [], "recent": []}
    try:
        from 公共.db_config import get_read_conn
        conn = get_read_conn()
    except Exception as exc:
        out["ok"] = False
        errors.append(f"MySQL 连接失败：{exc}")
        return out
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(`price` * `quantity`), 0) AS amount, "
                "SUM(`create_time` >= CURDATE()) AS today "
                "FROM `order`"
            )
            row = cur.fetchone() or {}
            out["total"] = int(row.get("total") or 0)
            out["amount"] = round(float(row.get("amount") or 0), 2)
            out["today"] = int(row.get("today") or 0)
            try:
                cur.execute("SELECT COUNT(*) AS c FROM `order` WHERE `pay_status` = 'unpaid'")
                out["unpaid"] = int((cur.fetchone() or {}).get("c") or 0)
            except Exception:
                pass
            try:
                cur.execute(
                    "SELECT `order_status` AS status, COUNT(*) AS c "
                    "FROM `order` GROUP BY `order_status` ORDER BY c DESC"
                )
                out["status_counts"] = [
                    {"status": str(r.get("status") or "未标记"), "count": int(r.get("c") or 0)}
                    for r in cur.fetchall() or []
                ]
            except Exception:
                pass
            cur.execute(
                "SELECT `id`, `goodsname`, `quantity`, `price`, `name`, `user_id`, "
                "`order_status`, `pay_status`, `create_time` "
                "FROM `order` ORDER BY `create_time` DESC LIMIT %s",
                (limit,),
            )
            for r in cur.fetchall() or []:
                out["recent"].append({
                    "id": str(r.get("id") or ""),
                    "goodsname": str(r.get("goodsname") or ""),
                    "quantity": int(r.get("quantity") or 0),
                    "price": float(r.get("price") or 0),
                    "name": str(r.get("name") or ""),
                    "user_id": str(r.get("user_id") or ""),
                    "order_status": str(r.get("order_status") or ""),
                    "pay_status": str(r.get("pay_status") or ""),
                    "create_time": str(r.get("create_time") or ""),
                })
    except Exception as exc:
        out["ok"] = False
        errors.append(f"订单统计失败：{exc}")
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return out


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

@bp.get("")
@bp.get("/")
def api_platform_cluster():
    err = _require_admin()
    if err:
        return err

    try:
        limit = max(1, min(int(request.args.get("limit") or 20), 100))
    except (TypeError, ValueError):
        limit = 20
    try:
        stock_limit = max(1, min(int(request.args.get("stock_limit") or 80), 500))
    except (TypeError, ValueError):
        stock_limit = 80

    errors = []
    state = _load_state()
    seed_raw = _seed_snapshot()
    seed_ok = seed_raw is not None
    seed = seed_raw or {}
    cfg = _dist_settings()

    # 依次尝试：环境变量 / config.json / 集群状态文件里记录的 A 地址。
    # 最后一项让「后端跑在 B 上」也能看到集群数据，不必手工配 KB_DIST_REDIS_URL。
    candidates = []
    for url in (os.environ.get("KB_DIST_REDIS_URL"),
                cfg.get("redis_url"),
                state.get("redis_url")):
        url = str(url or "").strip()
        if url and url not in candidates:
            candidates.append(url)
    if not candidates:
        candidates.append("redis://127.0.0.1:6379/0")

    r = None
    redis_url = candidates[0]
    redis_error = ""
    fallback_note = ""
    for index, url in enumerate(candidates):
        try:
            r = _redis_client(url)
            redis_url = url
            if index > 0:
                fallback_note = f"默认地址不可用，已自动改用 {_safe_url(url)}"
            break
        except Exception as exc:
            redis_error = f"{exc.__class__.__name__}: {exc}"
    if r is None:
        errors.append(f"集群 Redis 不可达（已尝试 {len(candidates)} 个地址）：{redis_error}")
    redis_local = any(tag in redis_url for tag in ("127.0.0.1", "localhost", "::1"))

    nodes, node_summary = _collect_nodes(r, state, seed, errors, redis_local=redis_local)
    queue = _collect_queue(r, errors)
    requests = _collect_requests(r, limit, errors)
    stock = _collect_stock(r, stock_limit, errors)
    orders = _collect_orders(limit, errors)

    db_cfg = {}
    try:
        from 公共.app_config import db_config
        raw = db_config() or {}
        db_cfg = {
            "host": raw.get("host") or "",
            "port": raw.get("port") or 3306,
            "database": raw.get("database") or "",
        }
    except Exception:
        pass

    expect = int(node_summary.get("expected") or 0)
    online = int(node_summary.get("online") or 0)
    health = {
        "redis": r is not None,
        "nodes_ok": bool(expect and online >= expect) if expect else online > 0,
        "queue_ok": queue.get("pending", 0) == 0,
        "pending": int(queue.get("pending") or 0),
        "online": online,
        "expected": expect,
    }

    return jsonify({
        "ok": True,
        "at": int(time.time()),
        "at_text": _fmt_ts(time.time()),
        "health": health,
        "config": {
            "seed": str(state.get("seed") or seed.get("seed") or ""),
            "seed_ok": seed_ok,
            "expect": expect,
            "backend": str(cfg.get("backend") or "redis"),
            "redis_url": _safe_url(redis_url),
            "redis_ok": r is not None,
            "redis_error": redis_error,
            "redis_fallback": fallback_note,
            "mysql": f"{db_cfg.get('host', '')}:{db_cfg.get('port', '')}/{db_cfg.get('database', '')}"
                     if db_cfg else "",
            "state_file": STATE_FILE if os.path.exists(STATE_FILE) else "",
            "state_updated_at": int(state.get("updated_at") or 0),
        },
        "node_summary": node_summary,
        "nodes": nodes,
        "queue": queue,
        "requests": requests,
        "stock": stock,
        "orders": orders,
        "errors": errors,
    })


@bp.get("/ping")
def api_platform_cluster_ping():
    """轻量连通性检查：只测 Redis、不扫键，供脚本或手工排查用。"""
    err = _require_admin()
    if err:
        return err
    cfg = _dist_settings()
    url = str(cfg.get("redis_url") or "redis://127.0.0.1:6379/0")
    started = time.time()
    try:
        r = _redis_client(url)
        r.ping()
        return jsonify({
            "ok": True, "url": _safe_url(url),
            "latency_ms": round((time.time() - started) * 1000, 1),
        })
    except Exception as exc:
        return jsonify({
            "ok": False, "url": _safe_url(url),
            "error": f"{exc.__class__.__name__}: {exc}",
        }), 503


@bp.get("/browser-pool")
def api_platform_cluster_browser_pool():
    """浏览器计算池：队列进度（来自 Redis）+ 在线机器与槽位（来自网关）。

    网关跑在 分布/server.js，和平台不是同一个进程；连不上时只返回队列部分，
    不让整个接口失败。
    """
    err = _require_admin()
    if err:
        return err

    out = {"ok": True, "gateway": None, "tasks": None, "errors": []}
    try:
        from 分布式.浏览器池 import 调度 as pool_sched
        out["tasks"] = pool_sched.stats()
    except Exception as exc:
        out["errors"].append(f"任务队列：{exc}")

    try:
        from 分布式.浏览器池.配置 import settings as pool_settings
        base = str(pool_settings().get("gateway_url") or "").rstrip("/")
        if base:
            with urllib.request.urlopen(base + "/api/pool/stats", timeout=3) as resp:
                out["gateway"] = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        out["errors"].append(f"网关：{exc}")

    return jsonify(out)


# ---------------------------------------------------------------------------
# 集群管理（写操作）：只动 A 的名单与本机进程
# ---------------------------------------------------------------------------

def _join_hosts(mod, advertise):
    """加入命令里的候选地址，把管理员当前访问的地址排最前（最能连通的）。"""
    hosts = [str(h).strip() for h in (mod._candidate_hosts(advertise) or []) if str(h).strip()]
    host = (request.host or "").split(":")[0].strip("[]")
    if host and host in hosts and hosts[0] != host:
        hosts.remove(host)
        hosts.insert(0, host)
    if not hosts and advertise:
        hosts = [advertise]
    return hosts


@bp.get("/join")
def api_platform_cluster_join():
    """生成给新机器粘贴的加入命令（与 `集群 invite` 打印的完全一致）。"""
    err = _require_admin()
    if err:
        return err
    try:
        mod = _cluster_module()
    except Exception as exc:
        return jsonify({"ok": False, "error": f"无法加载 集群.py：{exc}"}), 500

    state = _load_state()
    advertise = str(state.get("seed") or "").strip()
    if not advertise:
        try:
            advertise = mod._advertise_ip()
        except Exception:
            advertise = (request.host or "").split(":")[0]

    hosts = _join_hosts(mod, advertise)
    win, sh = mod._join_commands(advertise, hosts)
    seed = _seed_snapshot()
    seed_ok = seed is not None
    seed = seed or {}
    online = len(seed.get("nodes") or {}) + 1   # 注册表里的都是 B/C/D，再加 A
    expect = int(seed.get("expect") or state.get("expect") or 0)
    return jsonify({
        "ok": True,
        "advertise": advertise,
        "hosts": hosts,
        "expect": expect,
        "online": online,
        "seed_ok": seed_ok,
        "next": mod._next_slot_name(state),
        "commands": {"powershell": win, "shell": sh},
        "note": "同一局域网优先走局域网，不在同一网络时自动走 Tailscale；"
                "每台机器粘贴同一段即可，节点名由 A 按到达顺序分配。",
    })


@bp.post("/expect")
def api_platform_cluster_expect():
    """改预期台数：写状态文件即生效，种子服务不用重启（与 ./集群 3 等价）。"""
    err = _require_admin()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    try:
        expect = int(data.get("expect"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "台数必须是整数"}), 400
    if not 1 <= expect <= 99:
        return jsonify({"ok": False, "error": "台数需在 1–99 之间"}), 400

    state = _load_state()
    old = int(state.get("expect") or 0)
    if old == expect:
        return jsonify({"ok": True, "expect": expect, "old": old,
                        "next": _cluster_module()._next_slot_name(state),
                        "message": f"预期台数未变（仍是 {expect} 台）"})

    state["expect"] = expect
    state["updated_at"] = int(time.time())
    _save_state(state)
    online = len(_live_heartbeats()) or 1
    message = f"预期台数 {old} → {expect} 台，立即生效"
    if expect < online:
        message += f"；现有 {online} 台在跑不会被踢掉，要停某台请在它那台关机或执行 集群 stop"
    return jsonify({"ok": True, "expect": expect, "old": old, "online": online,
                    "next": _cluster_module()._next_slot_name(state),
                    "message": message})


@bp.post("/forget")
def api_platform_cluster_forget():
    """把机器从名单里摘掉（与 ./集群 forget C 等价），不远程停止它。"""
    err = _require_admin()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    names = data.get("names") or []
    if isinstance(names, str):
        names = [names]
    names = [str(n).strip() for n in names if str(n).strip()][:20]
    if not names:
        return jsonify({"ok": False, "error": "要移除哪台？请提供节点名、IP 或主机名"}), 400

    state = _load_state()
    nodes = state.get("nodes") or {}
    slots = state.get("slots") or {}
    live = _live_heartbeats()
    removed, skipped, still_live = [], [], []

    for raw in names:
        key = raw.upper()
        if key == "A":
            skipped.append("A 是种子节点，不能移除（集群状态都在它上面）")
            continue
        if key not in nodes and key not in slots:
            for name in list(slots) + list(nodes):
                info = slots.get(name) or nodes.get(name) or {}
                if raw.lower() in (str(info.get("ip") or "").lower(),
                                   str(info.get("hostname") or "").lower()):
                    key = name
                    break
        if key in nodes or key in slots:
            nodes.pop(key, None)
            slots.pop(key, None)
            removed.append(key)
            if key in live:
                still_live.append(key)
        else:
            skipped.append(f"名单里没有 {raw}")

    if removed:
        state["nodes"] = nodes
        state["slots"] = slots
        expect = int(state.get("expect") or 0)
        if expect:
            state["expect"] = max(1, expect - len(removed))
        state["updated_at"] = int(time.time())
        _save_state(state)

    return jsonify({
        "ok": True,
        "removed": removed,
        "skipped": skipped,
        "still_live": still_live,
        "expect": int(state.get("expect") or 0),
        "message": ("已移除 " + "、".join(removed)) if removed else "没有移除任何节点",
    })


@bp.post("/start")
def api_platform_cluster_start():
    """启动 A 的种子服务 + 本机 Worker（等价于 ./集群 up）。"""
    err = _require_admin()
    if err:
        return err
    state = _load_state()
    expect = int(state.get("expect") or 0) or 2
    try:
        result = _start_cluster(expect)
    except Exception as exc:
        return jsonify({"ok": False, "error": f"启动失败：{exc}"}), 500
    return jsonify({"ok": True, **result, "expect": expect, "log": os.path.basename(CLUSTER_LOG)})


@bp.post("/stop")
def api_platform_cluster_stop():
    """停止 A 上的种子服务与本机 Worker（B/C/D 会自动退出重试，不丢单）。"""
    err = _require_admin()
    if err:
        return err
    stopped, notes = _stop_cluster()
    return jsonify({
        "ok": True,
        "stopped": stopped,
        "notes": notes,
        "message": ("已停止：" + "、".join(stopped)) if stopped else "没有可停止的进程",
    })


@bp.post("/restart")
def api_platform_cluster_restart():
    """重启 A 的集群服务：先停再起（改了镜像或本机 Worker 卡住时用）。"""
    err = _require_admin()
    if err:
        return err
    state = _load_state()
    if _seed_snapshot() is not None and not int(state.get("seed_pid") or 0):
        return jsonify({
            "ok": False,
            "error": "种子服务是在终端前台启动的（没有 PID 记录），请回那个窗口按 Ctrl+C，"
                     "再点「启动集群」；或用 ./集群 down 停掉后台服务",
        }), 409
    stopped, notes = _stop_cluster()
    time.sleep(1.5)   # 等 8899 端口释放，否则新种子会报端口被占用
    state = _load_state()
    expect = int(state.get("expect") or 0) or 2
    try:
        result = _start_cluster(expect)
    except Exception as exc:
        return jsonify({"ok": False, "error": f"重启失败：{exc}",
                        "stopped": stopped, "notes": notes}), 500
    return jsonify({"ok": True, **result, "stopped": stopped, "notes": notes,
                    "expect": expect})
