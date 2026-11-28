#!/usr/bin/env python3
"""订单表分区工具：把 cs.order 改成按 user_id 的 KEY 分区。

用法：
    python 工具/订单分区.py check    # 查看当前分区状态
    python 工具/订单分区.py apply    # 应用分区（改主键 + 加分区）
    python 工具/订单分区.py rollback # 回滚为普通表（保留数据）

说明：
- 主键从 (id) 改为 (id, user_id)：MySQL 分区要求分区键在唯一索引中。
  id 由 uuid4 生成，实际仍全局唯一。
- 分区前会自动把 user_id 的 NULL 改为空串（分区键不可为 NULL 时的兼容处理）。
- 分区操作是 DDL，会锁表；请在低峰期执行，且提前备份。
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from 公共.db_config import get_conn


def check():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT PARTITION_NAME, PARTITION_METHOD, PARTITION_EXPRESSION, TABLE_ROWS "
                "FROM information_schema.PARTITIONS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='order' "
                "AND PARTITION_NAME IS NOT NULL ORDER BY PARTITION_ORDINAL_POSITION"
            )
            rows = cur.fetchall()
            cur.execute("SELECT COUNT(*) AS n FROM `order`")
            total = cur.fetchone()["n"]
        if not rows:
            print(f"当前未分区。订单总数 {total}。")
            return
        print(f"订单总数 {total}，分区数 {len(rows)}：")
        for r in rows:
            print(f"  {r['PARTITION_NAME']}: 方法={r['PARTITION_METHOD']} "
                  f"表达式={r['PARTITION_EXPRESSION']} 行数≈{r['TABLE_ROWS']}")
    finally:
        conn.close()


def apply(partitions=4):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT PARTITION_NAME FROM information_schema.PARTITIONS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='order' "
                "AND PARTITION_NAME IS NOT NULL LIMIT 1"
            )
            if cur.fetchone():
                print("已分区，无需重复应用。")
                return

            # 1. 主键改造：先删单列主键，再加联合主键
            cur.execute("ALTER TABLE `order` DROP PRIMARY KEY")
            cur.execute("ALTER TABLE `order` ADD PRIMARY KEY (`id`, `user_id`)")
            # 2. user_id 的 NULL 归一为空串（避免分区键 NULL 问题）
            cur.execute("UPDATE `order` SET user_id='' WHERE user_id IS NULL")
            # 3. 加 KEY 分区
            cur.execute(f"ALTER TABLE `order` PARTITION BY KEY(`user_id`) PARTITIONS {partitions}")
        conn.commit()
        print(f"分区完成：order 表已按 user_id 分成 {partitions} 个分区。")
    except Exception as e:
        conn.rollback()
        print(f"分区失败：{e}")
        print("提示：如报 'must include all columns in the table's partitioning function'，"
              "说明还有其它唯一索引未包含 user_id，需一并调整。")
    finally:
        conn.close()


def rollback():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT PARTITION_NAME FROM information_schema.PARTITIONS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='order' "
                "AND PARTITION_NAME IS NOT NULL LIMIT 1"
            )
            if not cur.fetchone():
                print("当前未分区，无需回滚。")
                return
            cur.execute("ALTER TABLE `order` REMOVE PARTITIONING")
            cur.execute("ALTER TABLE `order` DROP PRIMARY KEY")
            cur.execute("ALTER TABLE `order` ADD PRIMARY KEY (`id`)")
        conn.commit()
        print("已回滚：order 恢复为普通表，主键 (id)。数据保留。")
    except Exception as e:
        conn.rollback()
        print(f"回滚失败：{e}")
    finally:
        conn.close()


def main():
    p = argparse.ArgumentParser(description="订单表分区工具")
    p.add_argument("cmd", choices=["check", "apply", "rollback"])
    p.add_argument("--partitions", type=int, default=4, help="分区数，默认 4")
    args = p.parse_args()
    if args.cmd == "check":
        check()
    elif args.cmd == "apply":
        apply(args.partitions)
    else:
        rollback()


if __name__ == "__main__":
    main()
