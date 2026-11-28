"""订单表分区管理（MySQL 原生 KEY 分区）。

设计取舍：
- 不用「物理分表 + UNION VIEW」：视图不可写，需要改写 11 处 INSERT/UPDATE/DELETE，
  风险高。改用 MySQL 原生分区，表名仍是 `order`，读写 SQL 全部零改动。
- 分区键 user_id：同一用户的订单落在同一分区，便于按用户查询（分区裁剪）。
- MySQL 分区要求分区键包含在所有唯一索引中，因此主键从 (id) 改为 (id, user_id)。
  id 由 uuid4 生成，实际仍是全局唯一；业务层不再依赖数据库强制 id 单列唯一。

分区是「单机物理拆分」，为后续真正的多机分库打基础；它提升的是按 user_id
的查询裁剪与管理能力，写入并发仍受单机 mysqld 限制。真正多机写入见
「分库」方案（需 A/B 各跑 MySQL + 按 user_id 路由，属于更大改造）。

开关：config.json 的 database.sharding.enabled。分区操作由工具/订单分区.py 显式执行，
本模块只提供状态查询与辅助函数，不在业务链路中做任何路由。
"""
import os

from .db_config import get_conn

PARTITIONS = int(os.environ.get("KB_SHARD_COUNT", "4"))


def enabled():
    try:
        from .app_config import get
        return bool(get("database.sharding.enabled", False))
    except Exception:
        return False


def partition_status():
    """返回 order 表的分区信息列表。"""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT PARTITION_NAME, PARTITION_METHOD, PARTITION_EXPRESSION, "
                "TABLE_ROWS FROM information_schema.PARTITIONS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='order' "
                "AND PARTITION_NAME IS NOT NULL ORDER BY PARTITION_ORDINAL_POSITION"
            )
            return cur.fetchall()
    except Exception:
        return []
    finally:
        conn.close()
