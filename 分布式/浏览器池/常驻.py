"""浏览器池常驻脚本：生成任务、维护队列、看进度。

用法（在项目根目录执行）：
    .venv/bin/python -m 分布式.浏览器池.常驻 build
    .venv/bin/python -m 分布式.浏览器池.常驻 status
    .venv/bin/python -m 分布式.浏览器池.常驻 maintain --interval 10
    .venv/bin/python -m 分布式.浏览器池.常驻 reset

build 只负责把分片塞进 Redis 队列；真正下发由网关（分布/server.js）
按每台机器的空闲槽位主动来拉。这样任务再大也不会把网关撑爆。
"""
import argparse
import json
import sys
import time

from . import 内核, 协议, 调度
from .配置 import settings


# --------------------------------------------------------------------------
# 生成 K1 任务
# --------------------------------------------------------------------------

def _product_rows(ctx):
    rows = []
    for product in ctx.get("products") or []:
        pid = str(product.get("id") or "")
        if not pid:
            continue
        hot = (ctx.get("hot") or {}).get(pid) or {}
        rows.append({
            "pid": pid,
            "tag": str(product.get("tag") or "未分类"),
            "hot": float(hot.get("hot") or 0.0),
            "rating": float(hot.get("rating") or 0.0),
        })
    return rows


def _behavior_map(ctx):
    """把 (uid, pid) -> {view, cart} 的矩阵按用户聚合，省得每个用户都扫全表。"""
    out = {}
    for key, value in (ctx.get("beh_matrix") or {}).items():
        try:
            uid, pid = str(key[0]), str(key[1])
        except Exception:
            continue
        out.setdefault(uid, {})[pid] = [
            int(value.get("view") or 0),
            int(value.get("cart") or 0),
        ]
    return out


def _bought_ids(profile, ctx, predict_mod):
    """该顾客买过的商品 ID 集合（复购特征）。"""
    ids = []
    for order in predict_mod._user_orders(profile, ctx) or []:
        pid = str(order.get("product_id") or "")
        if not pid:
            match = predict_mod.profile_mod._match_product(order, ctx) or {}
            pid = str(match.get("id") or "")
        if pid:
            ids.append(pid)
    return ids


def build_k1(shard_users=None, top_k=None, limit_users=0):
    """按顾客切片生成任务并入队。返回 (ok, msg, 入队副本数)。"""
    cfg = settings()
    shard_users = max(1, int(shard_users or cfg["shard_users"]))
    top_k = max(1, int(top_k or cfg["top_k"]))

    from 智能分析 import 购买预测 as predict_mod

    ctx = predict_mod._context(None)
    profiles, _by_uid = predict_mod._prepare_profiles(ctx)
    if limit_users:
        profiles = profiles[:max(1, int(limit_users))]
    if not profiles:
        return False, "没有可计算的顾客（库里没有用户）", 0

    products = _product_rows(ctx)
    if not products:
        return False, "没有可计算的商品", 0

    beh_by_user = _behavior_map(ctx)
    table = 内核.sigmoid_table()

    users = []
    for profile in profiles:
        uid = str(profile.get("id"))
        tags = []
        for tag, count in (profile.get("top_tags_as_pairs") or []):
            tags.append([str(tag), int(count)])
        users.append({
            "uid": uid,
            "tags": tags,
            "order_count": int(profile.get("order_count") or 0),
            "bought": _bought_ids(profile, ctx, predict_mod),
            "beh": beh_by_user.get(uid) or {},
        })

    total_users = len(users)
    shards = [users[i:i + shard_users] for i in range(0, total_users, shard_users)]
    stamp = int(time.time())
    tasks = []
    for index, group in enumerate(shards):
        payload = {
            "kernel": "purchase_score",
            "shard": index,
            "shards": len(shards),
            "users_total": total_users,
            "users": group,
            "products": products,
            "weights": 内核._weights_dict(),
            "bias": 内核.BIAS,
            "top_k": top_k,
            "min_prob_int": int(round(内核.MIN_PROB * 10000)),
            "sigmoid": table,
        }
        tasks.append({
            "task_id": f"k1-{stamp}-{index:04d}",
            "payload": payload,
            "replicas": int(cfg["redundancy"]),
        })

    ok, msg, count = 调度.seed(tasks, expected_total=len(tasks))
    if not ok:
        return False, msg, 0
    return True, (f"已生成 {len(tasks)} 个分片（共 {total_users} 位顾客、"
                  f"{len(products)} 件商品，{msg}）"), count


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------

def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _cmd_build(args):
    # 首次运行会生成 RSA 密钥（纯 Python，几秒），放在这里预热，
    # 免得第一个来领任务的浏览器等这几秒
    协议.public_key()
    ok, msg, count = build_k1(args.shard_users, args.top_k, args.limit_users)
    print(("✓ " if ok else "✗ ") + msg)
    if ok:
        print("接下来：打开 分布/server.js 的 /pool.html?auto=1 链接，"
              "或执行 maintain 启动维护循环")
    return 0 if ok else 1


def _cmd_status(args):
    _print(调度.stats())
    cache = 调度.cache_read() or {}
    if cache:
        print(f"缓存：{len(cache.get('users') or {})} 位顾客，"
              f"完成 {cache.get('tasks_done')}/{cache.get('tasks_total')} 个分片，"
              f"更新时间 {time.strftime('%H:%M:%S', time.localtime(cache.get('at') or 0))}")
    return 0


def _cmd_maintain(args):
    interval = max(2, int(args.interval or 10))
    if args.once:
        _print(调度.maintenance())
        return 0
    print(f"维护循环已启动（每 {interval} 秒：超时重派 + 抽检）")
    try:
        while True:
            result = 调度.maintenance()
            if result.get("requeued") or result.get("checked"):
                print(f"[{time.strftime('%H:%M:%S')}] {result}", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("已停止")
    return 0


def _cmd_reset(args):
    from ..库存 import get_redis

    r = get_redis()
    for pattern in ("pool:queue", "pool:task:*", "pool:lease:*", "pool:result:*",
                    "pool:workers:*", "pool:accepted:*", "pool:deadline",
                    "pool:cache:*", "pool:meta"):
        cursor = 0
        while True:
            if "*" in pattern:
                cursor, keys = r.scan(cursor, match=pattern, count=200)
            else:
                keys, cursor = ([pattern], 0)
            if keys:
                r.delete(*keys)
            if cursor == 0:
                break
    print("✓ 队列与缓存已清空")
    return 0


def main():
    parser = argparse.ArgumentParser(description="浏览器计算池常驻脚本")
    sub = parser.add_subparsers(dest="cmd")

    p_build = sub.add_parser("build", help="生成 K1 任务并入队")
    p_build.add_argument("--shard-users", type=int, default=None, help="每片多少位顾客")
    p_build.add_argument("--top-k", type=int, default=None, help="每位顾客保留前几件商品")
    p_build.add_argument("--limit-users", type=int, default=0, help="只取前 N 位顾客（调试）")
    p_build.set_defaults(func=_cmd_build)

    p_status = sub.add_parser("status", help="查看队列与缓存进度")
    p_status.set_defaults(func=_cmd_status)

    p_maintain = sub.add_parser("maintain", help="超时重派 + 抽检")
    p_maintain.add_argument("--interval", type=int, default=10)
    p_maintain.add_argument("--once", action="store_true")
    p_maintain.set_defaults(func=_cmd_maintain)

    p_reset = sub.add_parser("reset", help="清空队列与缓存")
    p_reset.set_defaults(func=_cmd_reset)

    args = parser.parse_args()
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
