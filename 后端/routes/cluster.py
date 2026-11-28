"""集群数据接口：/api/platform/cluster

平台管理员查看「整个集群现在是什么样」的唯一入口。数据全部来自集群共享状态
（A 上的 Redis + MySQL），所以不管请求落到哪台机器，看到的都是同一份：

    nodes     计算节点：谁在算、开了几个进程、累计处理多少单、最后心跳多久前
    queue     订单队列：Stream 长度、消费组待确认、各消费者积压、最老消息闲置时长
    requests  异步下单请求：queued / processing / done / failed 计数与最近明细
    stock     Redis 实时库存 vs MySQL 账面库存、正在预占的数量
    orders    订单汇总（总数 / 今日 / 金额 / 状态分布 / 最近单据）
    config    种子地址、Redis、MySQL、预期台数等（口令一律脱敏）

接口只读，不做任何写操作；任一部分失败只影响该部分，其它数据照常返回，
失败原因统一放在 errors 里，前端直接展示，便于现场排查。
"""
import json
import os
import re
import socket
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


def _token_from_request():
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("X-Platform-Token")
            or request.args.get("token")
            or "")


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
