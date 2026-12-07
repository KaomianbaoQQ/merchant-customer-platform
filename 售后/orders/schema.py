"""
cs.order 表的建表 + 增删改查。

数据来源：Dify 工作流返回的 ops 数组（main.py 打印的那份 JSON）。
每个 op 形如：
    {"operate": "insert", "insert_id": "A001", "insert_goodsname": "电脑", ...}
    {"operate": "delete", "delete_id": "A001", "delete_goodsname": null, ...}
    {"operate": "update", "update_id": "A001", "update_goodsname": "手机", ...}
    {"operate": "select", "query_id": "A001",  "query_goodsname": "电脑", ...}

注意：order 是 MySQL 保留字，SQL 中表名必须写成 `order`（带反引号）。

两张表：
    cs.order        订单数据
    cs.operate_log  操作日志：每一次 insert / update / delete 都会记一条，
                    包含被操作的订单ID、商品（update 含新旧值）、操作人与操作时间。
"""
import json
import re
import threading
import time
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation

from 公共.db_config import get_conn, get_read_conn
from 物流.repository import ensure_logistics, create_logistics, waybill_exists
from 物流.status import compute_status, format_datetime

# order 为保留字，统一用反引号包裹。
# 分表采用 MySQL 原生 KEY 分区，表名不变，读写 SQL 无需改动。
TABLE = "`order`"

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS `order` (
    `id`          VARCHAR(64)  NOT NULL                     COMMENT '记录ID/订单号',
    `goodsname`   VARCHAR(255) DEFAULT NULL                 COMMENT '商品名称',
    `product_id`  VARCHAR(128) DEFAULT NULL                 COMMENT '商品ID（用于销量统计）',
    `sku_id`      VARCHAR(128) DEFAULT NULL                 COMMENT 'SKU ID',
    `sku_name`    VARCHAR(255) DEFAULT NULL                 COMMENT '规格名称',
    `reservation_id` VARCHAR(64) DEFAULT NULL              COMMENT '库存预占单号',
    `pay_status`  VARCHAR(16)  DEFAULT 'unpaid'            COMMENT 'unpaid/paid/cancelled',
    `name`        VARCHAR(64)  DEFAULT NULL                 COMMENT '操作人姓名',
    `user_id`     VARCHAR(64)  DEFAULT NULL                 COMMENT '操作人ID',
    `role`        VARCHAR(32)  DEFAULT NULL                 COMMENT '操作人角色',
    `address`     VARCHAR(255) DEFAULT NULL                 COMMENT '收货地址',
    `waybill`     VARCHAR(32)  DEFAULT NULL                 COMMENT '运单号（商家发货时填写）',
    `group_id`    VARCHAR(64)  DEFAULT NULL                 COMMENT '同一次结算的分组ID',
    `quantity`    INT          DEFAULT 1                    COMMENT '数量',
    `price`       DECIMAL(10,2) DEFAULT 0                   COMMENT '单价',
    `create_time` DATETIME     DEFAULT CURRENT_TIMESTAMP    COMMENT '创建时间',
    `update_time` DATETIME     DEFAULT CURRENT_TIMESTAMP
                               ON UPDATE CURRENT_TIMESTAMP  COMMENT '更新时间',
    PRIMARY KEY (`id`),
    KEY `idx_waybill` (`waybill`),
    KEY `idx_product` (`product_id`),
    KEY `idx_product_stats` (`product_id`, `quantity`, `price`, `user_id`),
    KEY `idx_reservation` (`reservation_id`),
    KEY `idx_user_time` (`user_id`, `create_time`),
    KEY `idx_merchant` (`merchant_id`),
    KEY `idx_merchant_stats` (`merchant_id`, `quantity`, `price`, `user_id`),
    KEY `idx_order_status` (`order_status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='订单表';
"""

#   pending_shipment 待发货（已下单，商家未发货）
#   shipped          待收货（已发货，用户未确认）
#   completed        已完成（用户确认收货 / 已签收）
#   cancelled        已取消（发货前用户取消）
ORDER_STATUS_TEXTS = {
    "pending_shipment": "待发货",
    "shipped": "待收货",
    "completed": "已完成",
    "cancelled": "已取消",
}

# 操作日志表：记录所有 insert / update / delete
LOG_TABLE = "`operate_log`"

CREATE_LOG_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS `operate_log` (
    `id`            BIGINT       NOT NULL AUTO_INCREMENT      COMMENT '日志自增ID',
    `operate`       VARCHAR(16)  NOT NULL                     COMMENT '操作类型：insert/update/delete',
    `order_id`      VARCHAR(64)  DEFAULT NULL                 COMMENT '被操作的订单ID',
    `goodsname`     VARCHAR(255) DEFAULT NULL                 COMMENT '商品名（update 为改后新值）',
    `old_goodsname` VARCHAR(255) DEFAULT NULL                 COMMENT '商品名旧值（仅 update）',
    `operator_name` VARCHAR(64)  DEFAULT NULL                 COMMENT '操作人姓名',
    `operator_id`   VARCHAR(64)  DEFAULT NULL                 COMMENT '操作人ID',
    `operator_role` VARCHAR(32)  DEFAULT NULL                 COMMENT '操作人角色',
    `create_time`   DATETIME     DEFAULT CURRENT_TIMESTAMP    COMMENT '操作时间',
    PRIMARY KEY (`id`),
    KEY `idx_order_id` (`order_id`),
    KEY `idx_operator` (`operator_id`),
    KEY `idx_create_time` (`create_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='订单操作日志表';
"""

def _column_exists(cur, table_name, column_name):
    cur.execute(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
        (table_name, column_name),
    )
    return cur.fetchone() is not None

def _index_exists(cur, table_name, index_name):
    cur.execute(
        "SELECT INDEX_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND INDEX_NAME=%s",
        (table_name, index_name),
    )
    return cur.fetchone() is not None

_ensured_at = 0.0
_ensure_lock = threading.Lock()
_ENSURE_TTL = 300.0  # 5 分钟内不重复跑 DDL 检查


def ensure_tables(force=False):
    """确保 cs.order 与 cs.operate_log 两张表都已存在。返回 (是否成功, 提示信息)。

    进程内带 TTL 守卫：原实现每次下单都跑一轮 DDL + 全表回填，是下单链路的
    串行瓶颈。改为 5 分钟最多检查一次；force=True 可强制检查（部署/迁移时用）。
    """
    global _ensured_at
    now = time.time()
    if not force and _ensured_at and (now - _ensured_at) < _ENSURE_TTL:
        return True, "表结构已就绪（缓存）"
    with _ensure_lock:
        now = time.time()
        if not force and _ensured_at and (now - _ensured_at) < _ENSURE_TTL:
            return True, "表结构已就绪（缓存）"
        try:
            conn = get_conn()
        except Exception as e:
            return False, f"数据库连接失败：{e}"
    try:
        with conn.cursor() as cur:
            cur.execute(CREATE_TABLE_SQL)
            cur.execute(CREATE_LOG_TABLE_SQL)
            # 老表补 quantity 字段
            if not _column_exists(cur, "order", "quantity"):
                cur.execute(
                    f"ALTER TABLE {TABLE} "
                    "ADD COLUMN `quantity` INT DEFAULT 1 COMMENT '数量' AFTER `waybill`"
                )
                cur.execute(f"SELECT id, goodsname FROM {TABLE}")
                for row in cur.fetchall():
                    name, qty = split_goods_qty(row.get("goodsname"))
                    if qty and qty > 0:
                        cur.execute(
                            f"UPDATE {TABLE} SET goodsname=%s, quantity=%s WHERE id=%s",
                            (name, qty, row["id"]),
                        )
            # 商品ID：用于把订单归属到具体商品，统计销量
            if not _column_exists(cur, "order", "product_id"):
                cur.execute(
                    f"ALTER TABLE {TABLE} "
                    "ADD COLUMN `product_id` VARCHAR(128) DEFAULT NULL COMMENT '商品ID' AFTER `goodsname`"
                )
                cur.execute(f"ALTER TABLE {TABLE} ADD KEY `idx_product` (`product_id`)")
            # 单价：用于统计销售额 / 退款金额
            if not _column_exists(cur, "order", "price"):
                cur.execute(
                    f"ALTER TABLE {TABLE} "
                    "ADD COLUMN `price` DECIMAL(10,2) DEFAULT 0 COMMENT '单价' AFTER `quantity`"
                )
            # 同一次结算的多件商品共用一个 group_id，便于商家合并发货
            if not _column_exists(cur, "order", "group_id"):
                cur.execute(
                    f"ALTER TABLE {TABLE} "
                    "ADD COLUMN `group_id` VARCHAR(64) DEFAULT NULL COMMENT '同一次结算的分组ID' AFTER `waybill`"
                )
            # 商家归属：混合下单时按商家拆单/各自发货/物流校验的精确依据
            if not _column_exists(cur, "order", "merchant_id"):
                cur.execute(
                    f"ALTER TABLE {TABLE} "
                    "ADD COLUMN `merchant_id` VARCHAR(64) DEFAULT NULL COMMENT '商品所属商家ID' AFTER `group_id`"
                )
                cur.execute(f"ALTER TABLE {TABLE} ADD KEY `idx_merchant` (`merchant_id`)")
            if not _column_exists(cur, "order", "merchant_name"):
                cur.execute(
                    f"ALTER TABLE {TABLE} "
                    "ADD COLUMN `merchant_name` VARCHAR(128) DEFAULT NULL COMMENT '商品所属店铺名' AFTER `merchant_id`"
                )
            # 平台商家列表的销量/销售额聚合：覆盖索引避免 10 万级订单逐行回表
            if not _index_exists(cur, "order", "idx_merchant_stats"):
                cur.execute(
                    f"ALTER TABLE {TABLE} ADD KEY `idx_merchant_stats` "
                    "(`merchant_id`, `quantity`, `price`, `user_id`)"
                )
            # 商品销量聚合（商户商品列表 / 平台商品列表）同样用覆盖索引
            if not _index_exists(cur, "order", "idx_product_stats"):
                cur.execute(
                    f"ALTER TABLE {TABLE} ADD KEY `idx_product_stats` "
                    "(`product_id`, `quantity`, `price`, `user_id`)"
                )
            # 收货人电话：下单时填写，商家发货可见
            if not _column_exists(cur, "order", "phone"):
                cur.execute(
                    f"ALTER TABLE {TABLE} "
                    "ADD COLUMN `phone` VARCHAR(32) DEFAULT NULL COMMENT '收货人电话' AFTER `address`"
                )
            new_columns = (
                ("sku_id", "ADD COLUMN `sku_id` VARCHAR(128) DEFAULT NULL COMMENT 'SKU ID'"),
                ("sku_name", "ADD COLUMN `sku_name` VARCHAR(255) DEFAULT NULL COMMENT '规格名称'"),
                ("reservation_id", "ADD COLUMN `reservation_id` VARCHAR(64) DEFAULT NULL COMMENT '库存预占单号'"),
                ("pay_status", "ADD COLUMN `pay_status` VARCHAR(16) DEFAULT 'unpaid' COMMENT '支付状态'"),
            )
            for col, ddl in new_columns:
                if not _column_exists(cur, "order", col):
                    cur.execute(f"ALTER TABLE {TABLE} {ddl}")
                    if col == "reservation_id":
                        cur.execute(f"ALTER TABLE {TABLE} ADD KEY `idx_reservation` (`reservation_id`)")
            # 订单生命周期状态：老表补列并回填（有运单→待收货，否则→待发货）
            if not _column_exists(cur, "order", "order_status"):
                cur.execute(
                    f"ALTER TABLE {TABLE} "
                    "ADD COLUMN `order_status` VARCHAR(16) DEFAULT 'pending_shipment' "
                    "COMMENT '生命周期：pending_shipment/shipped/completed/cancelled' AFTER `pay_status`"
                )
                cur.execute(f"ALTER TABLE {TABLE} ADD KEY `idx_order_status` (`order_status`)")
                cur.execute(
                    f"UPDATE {TABLE} SET order_status='shipped' WHERE waybill IS NOT NULL AND waybill <> ''"
                )
            # 入账标记：订单完成时给对应商家余额入账，避免重复入账
            if not _column_exists(cur, "order", "revenue_settled"):
                cur.execute(
                    f"ALTER TABLE {TABLE} "
                    "ADD COLUMN `revenue_settled` TINYINT DEFAULT 0 "
                    "COMMENT '平台是否已就该单给商家余额入账(0/1)' AFTER `order_status`"
                )
            _backfill_merchants(cur)
        conn.commit()
        _ensured_at = time.time()
        return True, "cs.order / cs.operate_log 表已就绪"
    except Exception as e:
        conn.rollback()
        return False, f"建表失败：{e}"
    finally:
        conn.close()

def _backfill_merchants(cur):
    """按 product_id 给存量订单补商家归属（商品已删除的订单保留 NULL，走名称兜底）。"""
    try:
        from 公共 import store
        products = store.list_products()
    except Exception:
        return
    pid_map = {
        str(p.get("id")): (str(p.get("owner_id") or ""), str(p.get("owner_name") or ""))
        for p in products if p.get("id")
    }
    cur.execute(
        f"SELECT id, product_id FROM {TABLE} "
        "WHERE merchant_id IS NULL AND product_id IS NOT NULL AND product_id <> ''"
    )
    for row in cur.fetchall():
        owner = pid_map.get(str(row.get("product_id")))
        if owner and owner[0]:
            cur.execute(
                f"UPDATE {TABLE} SET merchant_id=%s, merchant_name=%s WHERE id=%s",
                (owner[0], owner[1], row["id"]),
            )

def _write_log(cur, operate, order_id, goodsname, old_goodsname, operator):
    """
    写一条操作日志（复用业务操作同一个事务/游标，保证原子）。
    只在 insert / update / delete 成功时调用。
    """
    cur.execute(
        f"INSERT INTO {LOG_TABLE} "
        "(operate, order_id, goodsname, old_goodsname, operator_name, operator_id, operator_role) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (operate, order_id, goodsname, old_goodsname,
         operator.get("name"), operator.get("id"), operator.get("role")),
    )

def get_logs(limit=50):
    """查看最近的操作日志（按时间倒序）"""
    conn = get_read_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, operate, order_id, goodsname, old_goodsname, "
                f"operator_name, operator_id, operator_role, create_time "
                f"FROM {LOG_TABLE} ORDER BY id DESC LIMIT %s",
                (int(limit),),
            )
            rows = cur.fetchall()
        for r in rows:
            if r.get("create_time") is not None:
                r["create_time"] = str(r["create_time"])
        return rows
    finally:
        conn.close()

