"""售后模块 —— 退换货流程（退货 / 换货 / 退款）。

流程：
    1. 未发货（订单还没运单 / 物流）：
       - 退款、退货都**无需理由、无需商家同意、不走仲裁**，提交后直接完成；
       - 不允许申请换货（货还没发出，没有换货可言）。
    2. 已发货但顾客未确认收货（含物流按预计送达自动标为「已签收」）：
       可申请退货 / 换货 / 退款（需说明理由），不受时间窗限制；只能「整单退回」，
       原运单号不变、无需寄回。
    3. 已确认收货（真实签收，delivered_at 有值）：退货 5 分钟内、换货 10 分钟内有效
       （窗口以实际签收时间为起点）；可申请部分数量退换；退款不限时间窗。
    4. 同一订单允许多次申请，每次都是独立的售后单号
    5. 初始状态 requested（待商家确认），此阶段不生成快递单号
    6. 商家同意退/换货（仅已确认收货订单）→ 平台生成 7 位 return_waybill，
       用户凭此单号寄回；未确认收货订单直接整单退回、无需寄回
    7. 用户填写寄回物流单号并点「我已发出」→ 记录寄出时间，按默认等待时间算预计到仓时间
    8. 当前时间超过预计到仓时间：
       - 退货 → 退换完成（done）
       - 换货 → 商家已签收（received），等商家填写新运单号「重新发货」
    9. 换货：商家签收后填写新的 7 位运单号重新发货 → 换货完成（done），
       新运单登记进物流表，顾客可继续按新单号查物流
    10. 商家拒绝 → 用户可申请平台仲裁（arbitrating）

数据表 cs.return_order：
    id / order_id / user_id / user_name / goodsname
    type              return=退货 / exchange=换货 / refund=退款
    original_waybill 原运单号 / return_waybill 退货(换货)寄回物流单号
    reship_waybill    换货重新发货运单号（商家签收后填写）
    address / reason / carrier / status
    create_time / shipped_at 用户点「我已发出」时间 / estimated_arrival 预计到仓时间
"""
import threading
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from 公共.db_config import get_conn
from 物流.waybill import generate_7digit, load_default_delay
from 物流.repository import (
    create_logistics,
    ensure_logistics,
    register_return_logistics,
    update_return_logistics_shipped,
    waybill_exists,
)
from 物流.status import parse_datetime, format_datetime
from 售后.order import (
    effective_quantity, base_goodsname, order_status, normalize_waybill,
)

RETURN_TABLE = "`return_order`"
CARRIER = "测试商城速运"
_CENT = Decimal("0.01")   # 金额统一按分四舍五入，避免 float 累加误差

TYPE_TEXTS = {"return": "退货", "exchange": "换货", "refund": "退款"}
VALID_TYPES = tuple(TYPE_TEXTS.keys())

REFUND_STATUS_TEXTS = {
    "requested": "待商家处理",
    "returning": "退回中",
    "delivering": "派送中",
    "received": "商家签收",
    "refunded": "已退款",
    "rejected": "商家已拒绝，可申请平台仲裁",
    "arbitrating": "平台仲裁中",
    "approved": "商家已同意，请凭平台退货单号寄出",
    "shipping": "退货运输中",
    "done": "退款完成",
}
REFUND_FLOW = ["requested", "returning", "delivering", "received", "refunded"]
REFUND_TERMINAL = ("refunded", "rejected")

# 退货 / 换货状态流转：
RETURN_STATUS_TEXTS = {
    "requested": "待商家确认",
    "approved": "商家已同意，请填写寄回物流单号并寄出",
    "pending": "待寄出（请填写快递单号并点击「我已发出」）",
    "shipping": "退货运输中",
    "received": "商家已签收，等待重新发货",
    "done": "退换完成",
    "rejected": "商家已拒绝，可申请平台仲裁",
    "arbitrating": "平台仲裁中",
}
RETURN_WAIT_SHIP = ("approved", "pending")   # 等待用户寄出的状态
# 换货：寄回件已到仓（商家可签收并重新发货）的阶段
RETURN_WAIT_RESHIP = ("shipping", "received")
RETURN_TERMINAL = ("done", "rejected", "arbitrating")
# 进行中的退货 / 换货申请：还没走完，允许用户改主意换类型（换货 ↔ 退货）
RETURN_ACTIVE = ("requested", "pending", "approved", "shipping")

# 售后状态机：key 为当前状态，value 为允许流转到的状态集合。
# 退款：requested → returning → delivering → received → refunded（也可直接同意 / 拒绝 / 取消）；
# refunded / done / cancelled 为终态，不再允许流转。
REFUND_TRANSITIONS = {
    "requested": {"approved", "rejected", "returning", "refunded", "cancelled", "arbitrating"},
    "approved": {"returning", "refunded"},
    "returning": {"delivering", "received", "refunded"},
    # exposing_refund_status 的既有链路是 requested→returning→delivering→received→refunded，
    # delivering 必须能往 received 走，否则正常退款链路会被状态机拦住
    "delivering": {"received", "refunded"},
    "received": {"refunded"},
    "rejected": {"arbitrating"},
    "arbitrating": {"refunded", "rejected"},
    "refunded": set(),
    "done": set(),
    "cancelled": set(),
}

# 时间窗（分钟）：签收后允许退/换货的时间窗口；未签收不受限制
RETURN_WINDOW_MINUTES = 5      # 退货：实际签收后 5 分钟内（以 delivered_at 为起点）
EXCHANGE_WINDOW_MINUTES = 10   # 换货：实际签收后 10 分钟内

CREATE_RETURN_SQL = """
CREATE TABLE IF NOT EXISTS `return_order` (
    `id`                VARCHAR(32)  NOT NULL                 COMMENT '退换货/退款单号',
    `order_id`          VARCHAR(64)  DEFAULT NULL             COMMENT '原订单ID',
    `user_id`           VARCHAR(64)  DEFAULT NULL             COMMENT '申请用户ID',
    `user_name`         VARCHAR(64)  DEFAULT NULL             COMMENT '申请用户姓名',
    `goodsname`         VARCHAR(255) DEFAULT NULL             COMMENT '商品',
    `owner_id`          VARCHAR(64)  DEFAULT NULL             COMMENT '商品所属商户ID',
    `type`              VARCHAR(16)  DEFAULT 'return'         COMMENT 'return退货/exchange换货/refund退款',
    `quantity`          INT          DEFAULT 1                COMMENT '本次退换数量',
    `original_waybill`  VARCHAR(32)  DEFAULT NULL             COMMENT '原运单号',
    `return_waybill`    VARCHAR(32)  DEFAULT NULL             COMMENT '退货(换货)寄回物流单号',
    `reship_waybill`    VARCHAR(32)  DEFAULT NULL             COMMENT '换货重新发货运单号',
    `address`           VARCHAR(255) DEFAULT NULL             COMMENT '寄回地址',
    `reason`            TEXT                                  COMMENT '原因',
    `images`            TEXT                                  COMMENT '顾客上传的图片URL列表(JSON数组)',
    `carrier`           VARCHAR(64)  DEFAULT '测试商城速运' COMMENT '物流公司',
    `status`            VARCHAR(16)  DEFAULT 'pending'        COMMENT 'pending待寄出/shipping运输中/done完成；退款：requested/returning/delivering/received/refunded/rejected',
    `create_time`       DATETIME     DEFAULT CURRENT_TIMESTAMP COMMENT '申请时间',
    `shipped_at`        DATETIME     DEFAULT NULL             COMMENT '用户点「我已发出」时间',
    `estimated_arrival` DATETIME     DEFAULT NULL             COMMENT '预计到仓时间',
    `update_time`       DATETIME     DEFAULT CURRENT_TIMESTAMP
                                     ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    KEY `idx_order` (`order_id`),
    KEY `idx_user` (`user_id`),
    KEY `idx_owner` (`owner_id`),
    KEY `idx_waybill` (`return_waybill`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='退换货/退款表';
"""

# 哪怕没有接真实支付网关，也记录金额与去向，便于对账与演示讲解交易闭环。
CREATE_REFUND_LEDGER_SQL = """
CREATE TABLE IF NOT EXISTS `refund_ledger` (
    `id`            VARCHAR(32)  NOT NULL                     COMMENT '流水号',
    `return_id`     VARCHAR(32)  DEFAULT NULL                 COMMENT '关联售后单号',
    `order_id`      VARCHAR(64)  DEFAULT NULL                 COMMENT '原订单号',
    `user_id`       VARCHAR(64)  DEFAULT NULL                 COMMENT '顾客ID',
    `user_name`     VARCHAR(64)  DEFAULT NULL                 COMMENT '顾客姓名',
    `owner_id`      VARCHAR(64)  DEFAULT NULL                 COMMENT '商户ID',
    `type`          VARCHAR(16)  DEFAULT 'refund'             COMMENT 'refund退款/return退货退款/exchange换货退款',
    `amount`        DECIMAL(10,2) DEFAULT 0                   COMMENT '退款金额',
    `channel`       VARCHAR(64)  DEFAULT '原路退回(模拟)'       COMMENT '退款去向/渠道',
    `status`        VARCHAR(16)  DEFAULT 'done'               COMMENT 'done已退款',
    `remark`        VARCHAR(255) DEFAULT NULL                 COMMENT '备注',
    `create_time`   DATETIME     DEFAULT CURRENT_TIMESTAMP     COMMENT '记账时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_return` (`return_id`),
    KEY `idx_order` (`order_id`),
    KEY `idx_user` (`user_id`),
    KEY `idx_owner` (`owner_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='退款流水表';
"""

def _column_exists(cur, table_name, column_name):
    cur.execute(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
        (table_name, column_name),
    )
    return cur.fetchone() is not None

def _ensure_ledger_unique_return(cur):
    """保证 refund_ledger.return_id 上有唯一键 uq_return（同一售后单只记一笔退款）。

    老表建的是普通索引 idx_return，同时历史并发写入可能已产生重复流水：
    先按 return_id 去重（保留最小 id），再删普通索引、加唯一键。
    迁移属于 DDL，失败只打印不阻断（售后主流程不能因为没有唯一键就跑不了）。
    """
    try:
        cur.execute(
            "SELECT INDEX_NAME, NON_UNIQUE FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='refund_ledger' "
            "AND COLUMN_NAME='return_id'"
        )
        idx = {}
        for r in cur.fetchall() or []:
            idx[str(r.get("INDEX_NAME"))] = int(r.get("NON_UNIQUE") or 0)
        has_unique = ("uq_return" in idx and idx["uq_return"] == 0)
        if has_unique and "idx_return" not in idx:
            return
        if not has_unique:
            # 同一售后单只保留最小 id 的那条流水，其余重复记账删掉
            cur.execute(
                "DELETE l FROM `refund_ledger` l JOIN `refund_ledger` k "
                "ON l.return_id = k.return_id AND l.id > k.id "
                "WHERE l.return_id IS NOT NULL"
            )
        if "idx_return" in idx:
            cur.execute("ALTER TABLE `refund_ledger` DROP INDEX `idx_return`")
        if not has_unique:
            cur.execute("ALTER TABLE `refund_ledger` ADD UNIQUE KEY `uq_return` (`return_id`)")
    except Exception as e:
        print(f"[returns] refund_ledger 唯一索引迁移失败（不影响售后流程）：{e}", flush=True)

_ensure_done = False
_ensure_lock = threading.Lock()

def ensure_return_table():
    """确保 cs.return_order 存在，并补齐字段。返回 (是否成功, 提示信息)。

    建表 / 补字段属于 DDL，会加元数据锁，因此进程内只执行一次；
    后续调用直接返回，避免每个请求都跑 DDL 造成并发阻塞。
    """
    global _ensure_done
    if _ensure_done:
        return True, "cs.return_order 表已就绪"
    with _ensure_lock:
        if _ensure_done:
            return True, "cs.return_order 表已就绪"
        ok, msg = _ensure_return_table_once()
        if ok:
            _ensure_done = True
        return ok, msg

def _ensure_return_table_once():
    """真正执行建表 / 补字段（仅进程内首次调用时执行）。"""
    try:
        conn = get_conn()
    except Exception as e:
        return False, f"数据库连接失败：{e}"
    try:
        with conn.cursor() as cur:
            cur.execute(CREATE_RETURN_SQL)
            if not _column_exists(cur, "return_order", "type"):
                cur.execute(
                    f"ALTER TABLE {RETURN_TABLE} "
                    "ADD COLUMN `type` VARCHAR(16) DEFAULT 'return' "
                    "COMMENT 'return退货/exchange换货' AFTER `goodsname`"
                )
            if not _column_exists(cur, "return_order", "quantity"):
                cur.execute(
                    f"ALTER TABLE {RETURN_TABLE} "
                    "ADD COLUMN `quantity` INT DEFAULT 1 COMMENT '本次退换数量' AFTER `type`"
                )
            if not _column_exists(cur, "return_order", "owner_id"):
                cur.execute(
                    f"ALTER TABLE {RETURN_TABLE} "
                    "ADD COLUMN `owner_id` VARCHAR(64) DEFAULT NULL COMMENT '商品所属商户ID' AFTER `goodsname`"
                )
                cur.execute(f"ALTER TABLE {RETURN_TABLE} ADD KEY `idx_owner` (`owner_id`)")
            if not _column_exists(cur, "return_order", "reject_reason"):
                cur.execute(
                    f"ALTER TABLE {RETURN_TABLE} "
                    "ADD COLUMN `reject_reason` TEXT COMMENT '商家拒绝理由（说明为什么不通过）' AFTER `reason`"
                )
            if not _column_exists(cur, "return_order", "reship_waybill"):
                cur.execute(
                    f"ALTER TABLE {RETURN_TABLE} "
                    "ADD COLUMN `reship_waybill` VARCHAR(32) DEFAULT NULL "
                    "COMMENT '换货重新发货运单号' AFTER `return_waybill`"
                )
            # 退款流水表（资金变动留痕）
            cur.execute(CREATE_REFUND_LEDGER_SQL)
            # 幂等约束迁移：老表 return_id 是普通索引，先按 return_id 去重再加唯一键
            _ensure_ledger_unique_return(cur)
            if not _column_exists(cur, "return_order", "images"):
                cur.execute(
                    f"ALTER TABLE {RETURN_TABLE} "
                    "ADD COLUMN `images` TEXT COMMENT '顾客上传的图片URL列表(JSON数组)' AFTER `reason`"
                )
        conn.commit()
        return True, "cs.return_order / refund_ledger 表已就绪"
    except Exception as e:
        conn.rollback()
        return False, f"退换货表初始化失败：{e}"
    finally:
        conn.close()

