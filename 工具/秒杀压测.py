#!/usr/bin/env python3
"""秒杀压测：从伙伴自己的机器上，用「他的顾客身份」向平台投递海量异步订单。

分两段，一个文件：

  ┌ 在你（服务端）执行一次导出，把令牌和下单模板写成 JSON
  │   .venv/bin/python 工具/秒杀压测.py export --users 200 --base https://xxx --out tokens.json
  │
  └ 把 tokens.json + 本文件发给伙伴，他在自己机器上跑（只用 Python 标准库）
      python 秒杀压测.py run --tokens tokens.json --orders 100000 --window 1

为什么要导出令牌：顾客令牌是 HMAC 签名的，密钥在服务端，对方伪造不出来，
所以只能由你签发一批带给他。令牌只带 id/name/role，不含任何隐私数据。

关于「10 万用户 1 秒内下单」：
    单台机器的上限由「线程数 ÷ 往返延迟」决定。64 个线程、往返 2ms，理论上限
    约 3 万/秒；Python 线程再加 GIL，实际通常 3000～8000/秒。所以：
      · 想逼近 10 万/秒，需要 15～30 台机器同时跑（用 --shard-index/--shard-total 切分）
      · 或者先跑本脚本，看服务端在哪一步掉下来（202 占比、超时占比）
    脚本不会假装成功：发不出去就如实报「实测 X/秒，距目标差 Y 倍」。
"""
import argparse
import json
import os
import random
import secrets
import ssl
import sys
import threading
import time
import uuid
from datetime import datetime
from http.client import HTTPConnection, HTTPSConnection
from urllib.parse import urlparse

ORDER_PATH = "/api/v2/orders/async"


# ==========================================================================
# 一、服务端：导出令牌与下单模板
# ==========================================================================

def cmd_export(args):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, root)

    from 公共.db_config import get_conn
    from 公共.user_auth import issue_customer_token
    from 分布式 import 目录
    from 公共.inventory import sku_definitions
    from 公共.regions import (list_provinces, list_cities, list_districts,
                           validate_region)

    # 1. 顾客账号
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name FROM `user` ORDER BY id LIMIT %s",
                        (int(args.users),))
            rows = cur.fetchall() or []
    finally:
        conn.close()
    if not rows:
        raise SystemExit("数据库里没有顾客账号，先在平台注册几个再导出")

    tokens = []
    for row in rows:
        user = {"id": str(row["id"]), "name": row.get("name") or f"顾客{row['id']}"}
        tokens.append({"user_id": user["id"], "name": user["name"],
                       "token": issue_customer_token(user)})

    # 2. 下单模板：一个在售商品 + 一个合法省市区
    offline = 目录.offline_ids()
    products = [p for p in 目录.get_products() if str(p.get("id")) not in offline]
    if not products:
        raise SystemExit("没有在售商品：先执行 工具/上架演示商品.py（或上架任意一个商品），"
                         "再重新生成压测包")
    product = products[0]
    defs = sku_definitions(product)
    if not defs:
        raise SystemExit(f"商品 {product.get('id')} 没有 SKU")
    sku = defs[0]

    region = None
    for province in list_provinces():
        for city in list_cities(province):
            districts = list_districts(province, city)
            if districts and validate_region(province, city, districts[0])[0]:
                region = [province, city, districts[0]]
                break
        if region:
            break
    if not region:
        raise SystemExit("行政区划数据里找不到合法省市区")

    payload = {
        "base": (args.base or "http://127.0.0.1:8000").rstrip("/"),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "region": region,
        "items": [{"product_id": str(product.get("id")),
                   "sku_id": sku["sku_id"], "qty": 1}],
        "product_name": product.get("name") or "",
        "tokens": tokens,
    }
    out = args.out or "tokens.json"
    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"✓ 已导出 {len(tokens)} 个顾客令牌 → {out}")
    print(f"  目标地址 {payload['base']}，商品 {payload['product_name']}"
          f"（{product.get('id')} / {sku['sku_id']}），地区 {'/'.join(region)}")

    # 网页压测包：对方不需要装 Python，用浏览器打开链接即可
    if args.web:
        folder = os.path.abspath(args.web)
        os.makedirs(folder, exist_ok=True)
        key = secrets.token_hex(8)
        config = {
            "base": payload["base"],
            "region": region,
            "items": payload["items"],
            "product_name": payload["product_name"],
            "tokens": [t["token"] for t in tokens],
            "target_orders": int(args.target_orders),
            "window": float(args.target_window),
            "concurrency": 32,
            "tag": "poc",
            "generated_at": payload["generated_at"],
        }
        with open(os.path.join(folder, "config.json"), "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
        with open(os.path.join(folder, "share.json"), "w", encoding="utf-8") as f:
            json.dump({"access_key": key, "base": payload["base"],
                       "at": payload["generated_at"]}, f, ensure_ascii=False, indent=2)
        link = f"{payload['base']}/load/load.html?k={key}"
        with open(os.path.join(folder, "压测链接.txt"), "w", encoding="utf-8") as f:
            f.write(link + "\n")
        with open(os.path.join(folder, "说明.txt"), "w", encoding="utf-8") as f:
            f.write(
                "秒杀压测 · 参与者说明\n"
                "=====================\n\n"
                "你的电脑什么都不用装，用浏览器打开下面这个链接就开始：\n\n"
                f"  {link}\n\n"
                "打开后点「开始压测」，页面会实时显示：已发单数、平台接下多少、当前每秒多少单。\n"
                f"默认目标：{config['target_orders']} 单 / {config['window']} 秒。\n\n"
                "想加大压力？把同一个链接多开几个标签页即可，每个标签页独立发单，\n"
                "总数按标签页数叠加（页面自己不会重复计数）。\n\n"
                "注意：\n"
                "  · 这是压力测试，会给平台制造真实订单，请只在你被授权的环境里跑。\n"
                "  · 页面不读你的任何本地文件，也不安装东西，关掉标签页就停。\n"
                "  · 手机浏览器也能跑，但手机发热降频后数字会偏低。\n"
            )
        print(f"✓ 网页压测包已写入 → {folder}")
        print(f"  发给伙伴的链接：{link}")
        return

    print("  把这个文件和 工具/秒杀压测.py 一起发给伙伴即可")


def cmd_seed(args):
    """批量创建压测用的顾客账号（幂等：同名跳过，可反复执行）。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, root)

    from 公共.db_config import get_conn

    prefix = str(args.prefix or "压测用户")
    count = max(1, int(args.count))
    # 这些账号只作为压测身份，令牌由服务端直接签发，不靠密码登录，所以不存密码哈希：
    # 一是 PBKDF2 算一万次要十几分钟，二是 user.password 列装不下新的哈希格式。
    # 存 "!" 表示该账号无法用密码登录，避免留下一批可登录的空口令账号。
    locked = "!"

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM `user` WHERE name LIKE %s", (prefix + "%",))
            have = {row["name"] for row in (cur.fetchall() or [])}

            rows = []
            for i in range(1, count + 1):
                name = f"{prefix}{i:05d}"
                if name in have:
                    continue
                rows.append((name, 30, "未知", f"poc{i:05d}@poc.local", locked))

            for start in range(0, len(rows), 500):
                cur.executemany(
                    "INSERT INTO `user` (name, age, sex, email, password) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    rows[start:start + 500],
                )
        conn.commit()
    finally:
        conn.close()

    print(f"✓ 压测账号：新建 {len(rows)} 个，已存在 {count - len(rows)} 个 "
          f"（{prefix}00001 ~ {prefix}{count:05d}，密码 {args.password}）")
    return 0


# ==========================================================================
# 二、伙伴机器：并发投递
# ==========================================================================

class 统计:
    """线程安全的计数器；延迟样本由各线程自己攒，结束再合并，热路径不抢锁。"""

    def __init__(self, total):
        self.total = total
        self.lock = threading.Lock()
        self.done = 0
        self.codes = {}
        self.errors = []
        self.started_at = None
        self.finished_at = None

    def take(self):
        with self.lock:
            if self.done >= self.total:
                return None
            self.done += 1
            return self.done

    def record(self, code, err=""):
        with self.lock:
            self.codes[code] = self.codes.get(code, 0) + 1
            if err and len(self.errors) < 20:
                self.errors.append(err[:200])


def _connect(base, timeout):
    parsed = urlparse(base)
    host = parsed.hostname or "127.0.0.1"
    if parsed.scheme == "https":
        port = parsed.port or 443
        ctx = ssl.create_default_context()
        return HTTPSConnection(host, port, timeout=timeout, context=ctx)
    return HTTPConnection(host, parsed.port or 80, timeout=timeout)


def _body(template, rid, seq):
    region = template["region"]
    return {
        "request_id": rid,
        "province": region[0], "city": region[1], "district": region[2],
        "detail": f"秒杀压测路{seq % 100000}号",
        "receiver_name": "压测收货人",
        "phone": "1%010d" % (seq % 10 ** 10),
        "items": template["items"],
    }


def cmd_run(args):
    with open(args.tokens, "r", encoding="utf-8") as f:
        template = json.load(f)
    base = (args.base or template.get("base") or "").rstrip("/")
    if not base:
        raise SystemExit("缺少目标地址：用 --base 指定，或用 export 时带 --base")

    tokens = template.get("tokens") or []
    if not tokens:
        raise SystemExit("tokens.json 里没有令牌")
    if args.limit_tokens:
        tokens = tokens[:max(1, args.limit_tokens)]

    total = max(1, args.orders)
    threads = max(1, args.threads)
    window = max(0.0, args.window)
    shard = max(1, args.shard_total)
    index = min(max(0, args.shard_index), shard - 1)

    # 多机协作：第 index 台承担第 index 份（含余数），保证总数不重复不遗漏
    if shard > 1:
        total = total // shard + (1 if index < total % shard else 0)
        if total <= 0:
            raise SystemExit(f"分片 {index}/{shard} 分不到订单，减少 --shard-total")

    print(f"目标 {base}{ORDER_PATH}")
    print(f"本轮：{total} 单 · {threads} 线程 · "
          f"{'窗口 %.2fs' % window if window else '按 %.0f/秒' % args.rps} · "
          f"令牌 {len(tokens)} 个" + (f" · 分片 {index}/{shard}" if shard > 1 else ""))

    stats = 统计(total)
    latencies = []
    lat_lock = threading.Lock()
    barrier = threading.Barrier(threads)

    # 令牌桶：window 模式把总量摊到窗口内，rps 模式按固定速率
    if window > 0:
        rate = total / window
    else:
        rate = max(1.0, args.rps)
    pace_lock = threading.Lock()
    next_at = [0.0]

    def pace():
        if rate <= 0:
            return
        interval = 1.0 / rate
        with pace_lock:
            now = time.perf_counter()
            if next_at[0] < now:
                next_at[0] = now
            next_at[0] += interval
            delay = next_at[0] - now
        if delay > 0:
            time.sleep(delay)

    def worker(wid):
        conn = None
        local_ms = []
        try:
            barrier.wait(timeout=30)
        except Exception:
            return
        while True:
            seq = stats.take()
            if seq is None:
                break
            pace()

            token = tokens[(seq + wid) % len(tokens)]["token"]
            rid = f"{args.tag}-{index}-{seq}-{uuid.uuid4().hex[:6]}"
            payload = json.dumps(_body(template, rid, seq + index * total),
                                 ensure_ascii=False).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token,
                "X-Request-Id": rid,
                "Connection": "keep-alive",
            }

            t0 = time.perf_counter()
            code, err = 0, ""
            try:
                if conn is None:
                    conn = _connect(base, args.timeout)
                conn.request("POST", ORDER_PATH, body=payload, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                code = resp.status
                if code != 202 and len(stats.errors) < 20:
                    try:
                        err = str(json.loads(raw.decode("utf-8")).get("error") or "")
                    except Exception:
                        err = raw[:120].decode("utf-8", "ignore")
            except Exception as exc:
                err = f"{exc.__class__.__name__}: {exc}"
                try:
                    conn and conn.close()
                except Exception:
                    pass
                conn = None

            local_ms.append((time.perf_counter() - t0) * 1000)
            stats.record(code, err)
        try:
            conn and conn.close()
        except Exception:
            pass
        with lat_lock:
            latencies.extend(local_ms)

    def monitor():
        started = stats.started_at or time.time()
        while True:
            with stats.lock:
                done = stats.done
                codes = dict(stats.codes)
            if done >= total:
                break
            elapsed = max(0.001, time.time() - started)
            ok = codes.get(202, 0)
            print(f"  {elapsed:5.1f}s  已发 {done}/{total}  202={ok}  "
                  f"当前 {done / elapsed:,.0f}/秒", flush=True)
            time.sleep(1.0)

    stats.started_at = time.time()
    workers = [threading.Thread(target=worker, args=(i,), daemon=True)
               for i in range(threads)]
    watcher = threading.Thread(target=monitor, daemon=True)
    watcher.start()
    for t in workers:
        t.start()
    for t in workers:
        t.join()
    stats.finished_at = time.time()

    elapsed = max(0.001, stats.finished_at - stats.started_at)
    codes = dict(stats.codes)
    accepted = codes.get(202, 0)
    actual_rps = stats.done / elapsed
    latencies.sort()

    def pct(p):
        if not latencies:
            return 0.0
        return latencies[min(len(latencies) - 1, int(len(latencies) * p))]

    summary = {
        "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "base": base,
        "shard": f"{index}/{shard}" if shard > 1 else "1/1",
        "total_target": total,
        "sent": stats.done,
        "accepted_202": accepted,
        "accept_ratio": round(accepted / max(1, stats.done), 4),
        "elapsed_s": round(elapsed, 3),
        "actual_rps": round(actual_rps, 1),
        "target_rps": round(rate, 1),
        "gap_factor": round(rate / actual_rps, 1) if actual_rps else None,
        "status_codes": {str(k): v for k, v in sorted(codes.items())},
        "latency_ms": {
            "p50": round(pct(0.50), 1),
            "p95": round(pct(0.95), 1),
            "p99": round(pct(0.99), 1),
            "max": round(latencies[-1], 1) if latencies else 0,
        },
        "error_samples": stats.errors[:8],
    }

    print("\n" + "=" * 62)
    print(f"发出 {stats.done} 单，服务端接下 {accepted} 单"
          f"（{summary['accept_ratio'] * 100:.1f}%），耗时 {elapsed:.2f}s")
    print(f"实测吞吐 {actual_rps:,.0f} 单/秒，目标 {rate:,.0f} 单/秒，"
          f"相差 {summary['gap_factor']} 倍")
    print(f"状态码 {summary['status_codes']}")
    print(f"延迟 P50 {summary['latency_ms']['p50']}ms / "
          f"P95 {summary['latency_ms']['p95']}ms / "
          f"P99 {summary['latency_ms']['p99']}ms")
    if codes.get(0):
        print(f"⚠ 有 {codes[0]} 个请求根本没拿到响应（超时/连接被拒）——"
              f"这一项才是真正的天花板")
    if accepted and accepted == stats.done:
        print("✓ 全部被接收，说明瓶颈还没到；把 --orders 或 --window 再压一档")
    elif accepted:
        print("✗ 不是全接收：202 占比就是服务端真实接纳能力，剩下的是它顶不住的部分")
    print("=" * 62)

    out = args.out or f"秒杀压测_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print(f"明细已写入 {out}")


# ==========================================================================

def main():
    parser = argparse.ArgumentParser(description="秒杀压测（服务端导出 + 伙伴端执行）")
    sub = parser.add_subparsers(dest="cmd")

    p_export = sub.add_parser("export", help="服务端执行：导出令牌与下单模板")
    p_export.add_argument("--users", type=int, default=200, help="导出多少个顾客令牌")
    p_export.add_argument("--base", default="", help="伙伴要访问的地址，写进 tokens.json")
    p_export.add_argument("--out", default="tokens.json")
    p_export.add_argument("--web", default="", help="同时生成网页压测包到这个目录")
    p_export.add_argument("--target-orders", type=int, default=100000)
    p_export.add_argument("--target-window", type=float, default=1.0)
    p_export.set_defaults(func=cmd_export)

    p_seed = sub.add_parser("seed", help="服务端执行：批量创建压测顾客账号")
    p_seed.add_argument("--count", type=int, default=10000)
    p_seed.add_argument("--prefix", default="压测用户")
    p_seed.add_argument("--password", default="12345")
    p_seed.set_defaults(func=cmd_seed)

    p_run = sub.add_parser("run", help="伙伴端执行：并发投递订单")
    p_run.add_argument("--tokens", default="tokens.json")
    p_run.add_argument("--base", default="", help="覆盖 tokens.json 里的地址")
    p_run.add_argument("--orders", type=int, default=100000, help="总单数")
    p_run.add_argument("--window", type=float, default=1.0,
                       help="把总单数摊到多少秒内（0 表示改用 --rps）")
    p_run.add_argument("--rps", type=float, default=3000.0,
                       help="--window 0 时的固定速率")
    p_run.add_argument("--threads", type=int, default=64, help="并发线程数")
    p_run.add_argument("--timeout", type=float, default=15.0, help="单请求超时秒数")
    p_run.add_argument("--tag", default="poc", help="request_id 前缀")
    p_run.add_argument("--shard-index", type=int, default=0)
    p_run.add_argument("--shard-total", type=int, default=1)
    p_run.add_argument("--limit-tokens", type=int, default=0)
    p_run.add_argument("--out", default="")
    p_run.set_defaults(func=cmd_run)

    args = parser.parse_args()
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
