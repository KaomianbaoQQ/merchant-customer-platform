#!/usr/bin/env python3
"""异步订单 Worker：从 Kafka 拉取请求并落库到 MySQL。

用法：
    .venv/bin/python 分布式/Worker.py --workers 8

每个 Worker 进程属于同一个 Kafka 消费组，消息按分区分配给不同进程。
一次 poll 拿到的一批消息全部处理完才提交位点；单个消息失败会写入状态并回滚
Redis 预占，不会阻塞后续消息。
"""
import argparse
import multiprocessing as mp
import os
import socket
import sys
import time

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.dirname(
    __import__("os").path.abspath(__file__))))

from . import 库存, 状态, 消息
from .配置 import settings


def prepare():
    """启动前建表并从 MySQL 同步库存种子。"""
    from 售后.order import ensure_tables as ensure_order_tables
    from 公共.inventory import ensure_tables as ensure_stock_tables

    ok, msg = ensure_order_tables()
    if not ok:
        raise RuntimeError(f"订单表初始化失败：{msg}")
    ok, msg = ensure_stock_tables()
    if not ok:
        raise RuntimeError(f"库存表初始化失败：{msg}")
    ok, msg, count = 库存.seed_from_mysql(force=False)
    print(f"[worker] {msg}", flush=True)
    return count


def handle(payload, owner=""):
    """处理一条异步订单请求。返回处理结果字符串。

    owner 为持有抢占锁的节点标识；多节点部署时必须传入，避免 Kafka
    rebalance 后同一 request_id 被两个节点同时落库。
    """
    from 售后.order import create_checkout_orders

    rid = str(payload.get("request_id") or "").strip()
    if not rid:
        return "skip:no-request-id"

    current = 状态.get_status(rid)
    if current and current.get("status") in ("done", "failed"):
        return "skip:already-finished"

    # 原子抢占：抢不到的节点直接跳过，不读库、不改库存。
    if not 状态.claim(rid, owner or "local"):
        return "skip:claimed"

    try:
        状态.set_status(rid, "processing", user_id=str(payload.get("user", {}).get("id") or ""))

        ok, msg, order_ids = create_checkout_orders(
            payload.get("items") or [],
            payload.get("user") or {},
            payload.get("address") or "",
            None,
            phone=payload.get("phone"),
            receiver_name=payload.get("receiver_name"),
            lines=payload.get("lines"),
            reservation_id="poc:" + rid,
        )
        if ok:
            库存.commit(rid)
            状态.set_status(rid, "done", order_ids=order_ids, message=msg)
            return "done:" + str(len(order_ids or []))

        库存.release(rid)
        状态.set_status(rid, "failed", error=msg)
        return "failed:" + str(msg)[:120]
    finally:
        状态.release_claim(rid, owner or "local")


def run(worker_id, node_name=None):
    """单个 Worker 进程主循环。"""
    cfg = settings()
    node = str(node_name or os.environ.get("KB_DIST_NODE_NAME") or socket.gethostname()).strip()
    owner = f"{node}-{worker_id}"
    consumer = 消息.consumer()
    total = 0
    started = time.time()
    last_beat = 0.0
    print(f"[{owner}] 已加入消费组 {cfg['consumer_group']}", flush=True)
    状态.heartbeat(node, worker_id, processed=0)
    last_beat = time.time()
    try:
        while True:
            # 每 30 秒上报一次心跳，供集群 status 查看在线节点
            now = time.time()
            if now - last_beat >= 30:
                状态.heartbeat(node, worker_id, processed=total)
                last_beat = now
            batches = consumer.poll(timeout_ms=int(cfg["poll_timeout_ms"]),
                                    max_records=int(cfg["batch_size"]))
            if not batches:
                continue
            for _tp, records in batches.items():
                for record in records:
                    rid = str((record.value or {}).get("request_id") or "")
                    try:
                        result = handle(record.value, owner=owner)
                    except Exception as exc:
                        result = "error:" + str(exc)[:120]
                        if rid:
                            库存.release(rid)
                            状态.set_status(rid, "failed", error=result)
                            状态.release_claim(rid, owner)
                    total += 1
                    if total % 100 == 0:
                        rate = total / max(0.001, time.time() - started)
                        print(f"[{owner}] 已处理 {total} 条，{rate:.1f} 条/秒", flush=True)
            consumer.commit()
    except KeyboardInterrupt:
        pass
    finally:
        consumer.close()


def main():
    parser = argparse.ArgumentParser(description="分布式订单 POC Worker")
    parser.add_argument("--workers", type=int, default=4, help="Worker 进程数（默认 4）")
    parser.add_argument("--node-name", type=str, default=None,
                        help="节点标识，用于抢占锁与日志；默认取 KB_DIST_NODE_NAME 或主机名")
    args = parser.parse_args()

    prepare()
    node = str(args.node_name or os.environ.get("KB_DIST_NODE_NAME") or socket.gethostname()).strip()
    print(f"[worker] 节点标识 {node}，启动 {max(1, args.workers)} 个进程", flush=True)
    processes = []
    for i in range(max(1, args.workers)):
        p = mp.Process(target=run, args=(i, node), name=f"poc-order-worker-{i}")
        p.start()
        processes.append(p)
    try:
        for p in processes:
            p.join()
    except KeyboardInterrupt:
        for p in processes:
            p.terminate()
        for p in processes:
            p.join()


if __name__ == "__main__":
    main()
