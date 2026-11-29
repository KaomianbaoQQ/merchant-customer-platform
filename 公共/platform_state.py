"""平台（管理员）对商家 / 商品的管控状态（MySQL）。

原先存一份本地 JSON（商户界面/platform_state.json），8 并发下每次查询都要
读整份文件并抢文件锁；文件读坏还会被当成空状态（余额 / 罚款一起消失）。
现已迁入 MySQL：
    platform_merchant_state  商家停用 / 禁言 / 停用时被下架的商品
    platform_product_state   商品下架状态
    platform_fine            罚款记录
    merchant_wallet          商家余额 / 累计入账 / 累计罚款（DECIMAL，不用浮点）
    merchant_ledger          资金流水

客户后端（后端 Flask）与商户后台共用本模块：平台停用商家后商家登录被拒、
禁言后不能回复顾客（按天计到期自动解禁）、下架的商品不再对顾客展示、
停用商家时其全部在售商品被平台下架、小店余额随订单入账与罚款扣出。
"""
import json
import threading
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from 公共.db_config import get_conn

CREATE_SQL = (
    """
    CREATE TABLE IF NOT EXISTS `platform_merchant_state` (
        `merchant_id`  VARCHAR(64) NOT NULL                    COMMENT '商户 ID',
        `disabled`     TINYINT(1)  NOT NULL DEFAULT 0          COMMENT '是否停用',
        `muted_until`  DATETIME    DEFAULT NULL                COMMENT '禁言到期时间',
        `muted_days`   INT         NOT NULL DEFAULT 0          COMMENT '禁言天数',
        `disabled_offline_pids` JSON                           COMMENT '停用时刻被平台下架的商品ID',
        `update_time`  DATETIME    DEFAULT NULL,
        PRIMARY KEY (`merchant_id`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='商家管控状态';
    """,
    """
    CREATE TABLE IF NOT EXISTS `platform_product_state` (
        `product_id` VARCHAR(128) NOT NULL                    COMMENT '商品 ID',
        `offline`    TINYINT(1)   NOT NULL DEFAULT 0          COMMENT '是否下架',
        `reason`     VARCHAR(255) DEFAULT NULL                COMMENT '下架原因',
        `time`       DATETIME     DEFAULT NULL                COMMENT '操作时间',
        PRIMARY KEY (`product_id`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='商品下架状态';
    """,
    """
    CREATE TABLE IF NOT EXISTS `platform_fine` (
        `id`            BIGINT       NOT NULL AUTO_INCREMENT,
        `merchant_id`   VARCHAR(64)  NOT NULL,
        `merchant_name` VARCHAR(255) DEFAULT NULL,
        `amount`        DECIMAL(12,2) NOT NULL DEFAULT 0      COMMENT '罚款金额',
        `reason`        VARCHAR(255) DEFAULT NULL,
        `time`          DATETIME     DEFAULT NULL,
        PRIMARY KEY (`id`),
        KEY `idx_merchant_time` (`merchant_id`, `time`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='罚款记录';
    """,
    """
    CREATE TABLE IF NOT EXISTS `merchant_wallet` (
        `merchant_id`   VARCHAR(64) NOT NULL,
        `balance`       DECIMAL(12,2) NOT NULL DEFAULT 0      COMMENT '可用余额',
        `total_revenue` DECIMAL(12,2) NOT NULL DEFAULT 0      COMMENT '累计入账',
        `total_fine`    DECIMAL(12,2) NOT NULL DEFAULT 0      COMMENT '累计罚款',
        `updated_at`    DATETIME DEFAULT CURRENT_TIMESTAMP
                        ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (`merchant_id`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='商家钱包（金额精确到分）';
    """,
    """
    CREATE TABLE IF NOT EXISTS `merchant_ledger` (
        `id`          BIGINT        NOT NULL AUTO_INCREMENT,
        `merchant_id` VARCHAR(64)   NOT NULL,
        `type`        VARCHAR(16)   NOT NULL                  COMMENT 'revenue/fine',
        `amount`      DECIMAL(12,2) NOT NULL DEFAULT 0,
        `ref`         VARCHAR(64)   DEFAULT NULL              COMMENT '关联订单号',
        `note`        VARCHAR(255)  DEFAULT NULL,
        `time`        DATETIME      DEFAULT NULL,
        PRIMARY KEY (`id`),
        KEY `idx_merchant_time` (`merchant_id`, `time`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='商家资金流水';
    """,
)

_ensured = False
_ensure_lock = threading.Lock()

_CENT = Decimal("0.01")
_SECONDS_PER_DAY = 86400

def ensure_tables():
    """建表（幂等）。返回 (是否成功, 提示)。"""
    global _ensured
    if _ensured:
        return True, "平台状态表已就绪"
    with _ensure_lock:
        if _ensured:
            return True, "平台状态表已就绪"
        try:
            conn = get_conn()
        except Exception as e:
            return False, f"数据库连接失败：{e}"
        try:
            with conn.cursor() as cur:
                for sql in CREATE_SQL:
                    cur.execute(sql)
            conn.commit()
            _ensured = True
            return True, "cs.platform_* / merchant_wallet / merchant_ledger 表已就绪"
        except Exception as e:
            conn.rollback()
            return False, f"平台状态表建表失败：{e}"
        finally:
            conn.close()

def _conn():
    ok, msg = ensure_tables()
    if not ok:
        raise RuntimeError(msg)
    return get_conn()

def _dec(x):
    """把金额转成 Decimal，避免浮点累加误差（非法值会抛出 InvalidOperation）。"""
    return Decimal(str(x if x not in (None, "") else 0))

def _money(x):
    """金额四舍五入到分（两位小数）；非法值按 0 处理。"""
    try:
        return _dec(x).quantize(_CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0.00")

def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")

def _fmt(value):
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)

def _json_list(value):
    if isinstance(value, list):
        return value
    if not value:
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []

# 商家：停用 / 禁言 / 罚款 / 余额
def merchant_state(merchant_id):
    """返回商家管控状态。

    返回 {"disabled": bool, "muted": bool(按到期时间计算的有效禁言),
          "muted_until": str, "muted_days": int, "mute_remaining_days": int}
    """
    mid = str(merchant_id or "").strip()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT `disabled`, `muted_until`, `muted_days`, `disabled_offline_pids` "
                "FROM `platform_merchant_state` WHERE `merchant_id`=%s",
                (mid,),
            )
            item = cur.fetchone() or {}
    finally:
        conn.close()

    disabled = bool(item.get("disabled"))
    muted_until = _fmt(item.get("muted_until"))
    muted_days = int(item.get("muted_days") or 0)
    muted = False
    remaining = 0
    if muted_until:
        try:
            end = time.mktime(time.strptime(muted_until, "%Y-%m-%d %H:%M:%S"))
            diff = end - time.time()
            # 向上取整：刚禁言 N 天即显示 N 天，跨过到期时刻才归 0
            remaining = -(-int(diff) // _SECONDS_PER_DAY) if diff > 0 else 0
            if remaining < 0:
                remaining = 0
            muted = time.time() < end
        except (ValueError, OverflowError):
            muted = False
            remaining = 0
    return {
        "disabled": disabled,
        "muted": muted,
        "muted_until": muted_until,
        "muted_days": muted_days,
        "mute_remaining_days": remaining,
        "disabled_offline_pids": _json_list(item.get("disabled_offline_pids")),
    }

def is_merchant_disabled(merchant_id):
    return merchant_state(merchant_id)["disabled"]

def is_merchant_muted(merchant_id):
    return merchant_state(merchant_id)["muted"]

def mute_remaining_days(merchant_id):
    return merchant_state(merchant_id)["mute_remaining_days"]

def set_merchant_flag(merchant_id, key, value, days=0):
    """设置商家的 disabled / muted 标记。

    - disabled: value 为 True/False。
    - muted:    value 为真时按 days 天禁言（days<=0 视为 1 天）；value 为假则解除禁言。
    返回设置后的状态 dict。
    """
    if key == "disabled":
        return set_merchant_disabled(merchant_id, bool(value))
    if key == "muted":
        return set_merchant_muted(merchant_id, int(days) if value else 0)
    raise ValueError("不支持的商家标记：" + str(key))

def set_merchant_disabled(merchant_id, value, offline_pids=None):
    """停用 / 恢复商家账号。返回设置后的状态 dict。

    offline_pids 仅在 value=True 时生效：记录「停用时刻在售、被平台下架」的商品 ID，
    便于恢复账号时把这批商品恢复上架（其它原本就下架的商品不受影响）。
    """
    mid = str(merchant_id or "").strip()
    pids = json.dumps(list(offline_pids or []) if value else [], ensure_ascii=False)
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO `platform_merchant_state` "
                "(`merchant_id`, `disabled`, `disabled_offline_pids`, `update_time`) "
                "VALUES (%s, %s, %s, %s) ON DUPLICATE KEY UPDATE "
                "`disabled`=VALUES(`disabled`), "
                "`disabled_offline_pids`=VALUES(`disabled_offline_pids`), "
                "`update_time`=VALUES(`update_time`)",
                (mid, bool(value), pids, _now()),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return merchant_state(mid)

def set_merchant_muted(merchant_id, days):
    """按天禁言 / 解除禁言。days>0 时禁言 days 天；days<=0 解除。返回状态 dict。"""
    mid = str(merchant_id or "").strip()
    days = int(days or 0)
    muted_until = (
        time.strftime("%Y-%m-%d %H:%M:%S",
                      time.localtime(time.time() + days * _SECONDS_PER_DAY))
        if days > 0 else None
    )
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO `platform_merchant_state` "
                "(`merchant_id`, `muted_until`, `muted_days`, `update_time`) "
                "VALUES (%s, %s, %s, %s) ON DUPLICATE KEY UPDATE "
                "`muted_until`=VALUES(`muted_until`), "
                "`muted_days`=VALUES(`muted_days`), "
                "`update_time`=VALUES(`update_time`)",
                (mid, muted_until, days if days > 0 else 0, _now()),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return merchant_state(mid)

def add_fine(merchant_id, merchant_name, amount, reason):
    """给商家记一笔罚款，并从余额中扣出。返回 (是否成功, 提示, 罚款记录)。"""
    try:
        amt = _dec(amount).quantize(_CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return False, "罚款金额必须是数字", None
    if amt <= 0:
        return False, "罚款金额必须大于 0", None
    reason = str(reason or "").strip()
    if not reason:
        return False, "请填写罚款原因", None

    mid = str(merchant_id or "").strip()
    name = str(merchant_name or "").strip()
    now = _now()
    entry = {
        "merchant_id": mid,
        "merchant_name": name,
        "amount": float(amt),
        "reason": reason,
        "time": now,
    }
    # 罚款记录、余额扣出、流水在同一个事务里完成，避免中途失败只罚不扣
    conn = _conn()
    try:
        conn.begin()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO `platform_fine` "
                "(`merchant_id`, `merchant_name`, `amount`, `reason`, `time`) "
                "VALUES (%s, %s, %s, %s, %s)",
                (mid, name, amt, reason, now),
            )
            _apply_wallet(cur, mid, balance_delta=-amt, fine_delta=amt)
            cur.execute(
                "INSERT INTO `merchant_ledger` "
                "(`merchant_id`, `type`, `amount`, `ref`, `note`, `time`) "
                "VALUES (%s, 'fine', %s, '', %s, %s)",
                (mid, amt, reason, now),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return True, f"已对「{name or mid}」罚款 {entry['amount']} 元（已从余额扣出）", entry

# 余额：入账（订单完成）/ 扣出（罚款）/ 流水
def _apply_wallet(cur, mid, balance_delta=Decimal("0"), revenue_delta=Decimal("0"),
                  fine_delta=Decimal("0")):
    """把钱包三个字段按增量更新（同事务内调用）。"""
    cur.execute(
        "INSERT IGNORE INTO `merchant_wallet` "
        "(`merchant_id`, `balance`, `total_revenue`, `total_fine`) VALUES (%s, 0, 0, 0)",
        (mid,),
    )
    cur.execute(
        "UPDATE `merchant_wallet` SET `balance`=`balance`+%s, "
        "`total_revenue`=`total_revenue`+%s, `total_fine`=`total_fine`+%s "
        "WHERE `merchant_id`=%s",
        (balance_delta, revenue_delta, fine_delta, mid),
    )

def get_balance(merchant_id):
    """返回 {'balance','total_revenue','total_fine'}（浮点，缺省为 0）。"""
    mid = str(merchant_id or "").strip()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT `balance`, `total_revenue`, `total_fine` "
                "FROM `merchant_wallet` WHERE `merchant_id`=%s",
                (mid,),
            )
            item = cur.fetchone() or {}
    finally:
        conn.close()
    return {
        "balance": float(_money(item.get("balance"))),
        "total_revenue": float(_money(item.get("total_revenue"))),
        "total_fine": float(_money(item.get("total_fine"))),
    }

def credit_revenue(merchant_id, amount, ref="", note=""):
    """订单完成入账：增加余额与累计入账，并写一笔流水。返回最新余额 dict。"""
    amt = _money(amount)
    mid = str(merchant_id or "").strip()
    if amt <= 0:
        return get_balance(mid)
    conn = _conn()
    try:
        conn.begin()
        with conn.cursor() as cur:
            _apply_wallet(cur, mid, balance_delta=amt, revenue_delta=amt)
            cur.execute(
                "INSERT INTO `merchant_ledger` "
                "(`merchant_id`, `type`, `amount`, `ref`, `note`, `time`) "
                "VALUES (%s, 'revenue', %s, %s, %s, %s)",
                (mid, amt, str(ref or "").strip(), str(note or "").strip(), _now()),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_balance(mid)

def deduct_fine(merchant_id, amount, reason=""):
    """罚款扣出：减少余额与增加累计罚款，并写一笔流水。返回最新余额 dict。"""
    amt = _money(amount)
    mid = str(merchant_id or "").strip()
    if amt <= 0:
        return get_balance(mid)
    conn = _conn()
    try:
        conn.begin()
        with conn.cursor() as cur:
            _apply_wallet(cur, mid, balance_delta=-amt, fine_delta=amt)
            cur.execute(
                "INSERT INTO `merchant_ledger` "
                "(`merchant_id`, `type`, `amount`, `ref`, `note`, `time`) "
                "VALUES (%s, 'fine', %s, '', %s, %s)",
                (mid, amt, str(reason or "").strip(), _now()),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_balance(mid)

def list_ledger(merchant_id=None):
    """余额流水（最新在前）。可按商家过滤。"""
    mid = str(merchant_id or "").strip()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            if mid:
                cur.execute(
                    "SELECT `merchant_id`, `type`, `amount`, `ref`, `note`, `time` "
                    "FROM `merchant_ledger` WHERE `merchant_id`=%s "
                    "ORDER BY `time` DESC, `id` DESC",
                    (mid,),
                )
            else:
                cur.execute(
                    "SELECT `merchant_id`, `type`, `amount`, `ref`, `note`, `time` "
                    "FROM `merchant_ledger` ORDER BY `time` DESC, `id` DESC"
                )
            rows = cur.fetchall() or []
    finally:
        conn.close()
    return [{
        "merchant_id": str(r.get("merchant_id") or ""),
        "type": r.get("type") or "",
        "amount": float(_money(r.get("amount"))),
        "ref": r.get("ref") or "",
        "note": r.get("note") or "",
        "time": _fmt(r.get("time")),
    } for r in rows]

def list_fines(merchant_id=None):
    """罚款记录，可按商家过滤（最新在前）。"""
    mid = str(merchant_id or "").strip()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            if mid:
                cur.execute(
                    "SELECT `merchant_id`, `merchant_name`, `amount`, `reason`, `time` "
                    "FROM `platform_fine` WHERE `merchant_id`=%s "
                    "ORDER BY `time` DESC, `id` DESC",
                    (mid,),
                )
            else:
                cur.execute(
                    "SELECT `merchant_id`, `merchant_name`, `amount`, `reason`, `time` "
                    "FROM `platform_fine` ORDER BY `time` DESC, `id` DESC"
                )
            rows = cur.fetchall() or []
    finally:
        conn.close()
    return [{
        "merchant_id": str(r.get("merchant_id") or ""),
        "merchant_name": r.get("merchant_name") or "",
        "amount": float(_money(r.get("amount"))),
        "reason": r.get("reason") or "",
        "time": _fmt(r.get("time")),
    } for r in rows]

def fine_total(merchant_id):
    mid = str(merchant_id or "").strip()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(`amount`), 0) AS total "
                "FROM `platform_fine` WHERE `merchant_id`=%s",
                (mid,),
            )
            row = cur.fetchone() or {}
    finally:
        conn.close()
    return round(float(_money(row.get("total"))), 2)

# 商品：下架 / 恢复
def product_state(product_id):
    """返回 {"offline": bool, "reason": str, "time": str}。"""
    pid = str(product_id or "").strip()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT `offline`, `reason`, `time` FROM `platform_product_state` "
                "WHERE `product_id`=%s",
                (pid,),
            )
            item = cur.fetchone() or {}
    finally:
        conn.close()
    return {
        "offline": bool(item.get("offline")),
        "reason": item.get("reason") or "",
        "time": _fmt(item.get("time")),
    }

def is_product_offline(product_id):
    return product_state(product_id)["offline"]

def set_product_offline(product_id, offline, reason=""):
    """平台下架 / 恢复商品。返回设置后的状态 dict。"""
    pid = str(product_id or "").strip()
    if not pid:
        raise ValueError("缺少商品ID")
    conn = _conn()
    try:
        with conn.cursor() as cur:
            if offline:
                cur.execute(
                    "INSERT INTO `platform_product_state` "
                    "(`product_id`, `offline`, `reason`, `time`) VALUES (%s, 1, %s, %s) "
                    "ON DUPLICATE KEY UPDATE `offline`=1, `reason`=VALUES(`reason`), "
                    "`time`=VALUES(`time`)",
                    (pid, str(reason or "").strip(), _now()),
                )
            else:
                cur.execute(
                    "DELETE FROM `platform_product_state` WHERE `product_id`=%s", (pid,)
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return product_state(pid)

def offline_product_ids():
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT `product_id` FROM `platform_product_state` WHERE `offline`=1"
            )
            rows = cur.fetchall() or []
    finally:
        conn.close()
    return {str(r["product_id"]) for r in rows}
