"""共享数据存储：商品（MySQL）；图片（本地文件）；商户 ↔ 顾客会话已迁到 MongoDB。

商户后台（商户界面/后端服务 server.py）与客户后端（后端 Flask）共用本模块，
从而保证「商家上架商品 → 客户前端立即可见」以及「顾客发消息 → 商家可回复」。

商品原先存 商户界面/products.json：每次读写都要拿全局文件锁并整份重写，
8 并发下列表接口互相排队（实测 p50 15 秒），文件读坏还会被当成空数据。
现已迁入 MySQL `cs.product`，对外函数名 / 参数 / 返回结构保持不变，
调用点（商户后台、客户商城、平台后台、订单 worker）无需改动。

商品只保存 SKU 定义（sku_id / name / price）；库存数量由 公共/inventory.py
单点维护在 MySQL `cs.sku_stock`，避免双写不一致。
"""
import json
import os
import re
import threading
import time
import uuid

# 聊天记录（售前会话）转发到 MongoDB 实现，调用点保持不变
from 公共.chat_store import (  # noqa: F401
    append_message,
    get_thread,
    list_conversations,
    mark_human_ack,
    mark_needs_human,
    mark_read,
    mark_return_intent,
    clear_return_intent,
    search_threads,
    set_thread_meta,
)
from 公共.db_config import get_conn

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 可写数据目录：默认项目内的 商户界面/；容器部署时用 KB_DATA_DIR 指向挂载卷。
# 商品与平台状态已在 MySQL，这里只剩图片等文件。
MERCHANT_DIR = os.environ.get("KB_DATA_DIR") or os.path.join(ROOT_DIR, "商户界面")
UPLOAD_IMAGE_DIR = os.path.join(MERCHANT_DIR, "images")
LEGACY_IMAGE_DIR = os.path.join(ROOT_DIR, "商品咨询", "商品图片")
# 新上传的图片优先，历史图片目录兜底
IMAGE_DIRS = (UPLOAD_IMAGE_DIR, LEGACY_IMAGE_DIR)

_ALLOWED_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif")

# 表结构
CREATE_SQL = """
CREATE TABLE IF NOT EXISTS `product` (
    `seq`         BIGINT       NOT NULL AUTO_INCREMENT,
    `id`          VARCHAR(128) NOT NULL                  COMMENT '商品 ID',
    `name`        VARCHAR(255) NOT NULL DEFAULT ''       COMMENT '商品名称',
    `tag`         VARCHAR(64)  NOT NULL DEFAULT '未分类' COMMENT '自由类目',
    `price`       DECIMAL(10,2) NOT NULL DEFAULT 0       COMMENT '展示价（以 SKU 价为准）',
    `desc`        TEXT                                   COMMENT '商品描述',
    `images`      JSON                                   COMMENT '多图',
    `img`         VARCHAR(255) DEFAULT NULL              COMMENT '首图（兼容旧数据）',
    `specs`       JSON                                   COMMENT '参数 [[名, 值], ...]',
    `skus`        JSON                                   COMMENT 'SKU 定义（不含库存）',
    `owner_id`    VARCHAR(64)  DEFAULT NULL              COMMENT '商户 ID',
    `owner_name`  VARCHAR(255) DEFAULT NULL              COMMENT '商户店铺名',
    `views`       INT          NOT NULL DEFAULT 0        COMMENT '浏览量',
    `created_at`  DATETIME     DEFAULT NULL,
    `updated_at`  DATETIME     DEFAULT NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_seq` (`seq`),
    KEY `idx_owner` (`owner_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='商品表';
"""

_COLS = ("`seq`, `id`, `name`, `tag`, `price`, `desc`, `images`, `img`, `specs`, `skus`, "
         "`owner_id`, `owner_name`, `views`, `created_at`, `updated_at`")

_ensured = False
_ensure_lock = threading.Lock()

def ensure_tables():
    """建表（幂等）。返回 (是否成功, 提示)。"""
    global _ensured
    if _ensured:
        return True, "商品表已就绪"
    with _ensure_lock:
        if _ensured:
            return True, "商品表已就绪"
        try:
            conn = get_conn()
        except Exception as e:
            return False, f"数据库连接失败：{e}"
        try:
            with conn.cursor() as cur:
                cur.execute(CREATE_SQL)
            conn.commit()
            _ensured = True
            return True, "cs.product 表已就绪"
        except Exception as e:
            conn.rollback()
            return False, f"商品表建表失败：{e}"
        finally:
            conn.close()

def _conn():
    ok, msg = ensure_tables()
    if not ok:
        raise RuntimeError(msg)
    return get_conn()

# 底层转换
def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")

def _fmt(value):
    """DATETIME → 'YYYY-MM-DD HH:MM:SS'；空值返回空串。"""
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)

def _num(value):
    """DECIMAL → int（整数时）或 float，与原先 JSON 里的数字类型保持一致。"""
    try:
        num = float(value or 0)
    except (TypeError, ValueError):
        return 0
    return int(num) if num.is_integer() else num

def _json_list(value):
    """JSON 列 → list；空值 / 非法值返回 []。"""
    if isinstance(value, list):
        return value
    if not value:
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []

def _dump(value):
    return json.dumps(value, ensure_ascii=False)

def _to_int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0

def _row_to_product(row):
    images = _json_list(row.get("images"))
    return {
        "id": str(row.get("id") or ""),
        "name": row.get("name") or "",
        "tag": row.get("tag") or "未分类",
        "price": _num(row.get("price")),
        "desc": row.get("desc") or "",
        "images": images,
        "img": row.get("img") or (images[0] if images else ""),
        "specs": _json_list(row.get("specs")),
        "skus": _json_list(row.get("skus")),
        "owner_id": str(row.get("owner_id") or ""),
        "owner_name": str(row.get("owner_name") or ""),
        "views": _to_int(row.get("views")),
        "created_at": _fmt(row.get("created_at")),
        "updated_at": _fmt(row.get("updated_at")),
    }

def _product_params(product):
    return (
        product["id"], product["name"], product["tag"], product["price"],
        product["desc"], _dump(product["images"]), product["img"],
        _dump(product["specs"]), _dump(product["skus"]),
        product["owner_id"] or None, product["owner_name"] or None,
        product["views"], product["created_at"], product["updated_at"],
    )

# 商品 CRUD
def new_product_id(name):
    slug = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fa5]+", "-", str(name or "")).strip("-")
    return (slug or "product") + "-" + time.strftime("%Y%m%d%H%M%S")

def normalize_product(body, existing=None):
    """把任意商户提交的数据整理成统一商品结构。

    字段：id / name / tag（自由类目）/ price / desc / images（多图）/
          img（首图，兼容旧数据）/ specs（[[参数名, 参数值], ...]）/
          skus（[{sku_id, name, price}, ...]，可售规格；库存数不落盘）
    """
    body = body or {}
    src = dict(existing or {})
    src.update(body)

    name = str(src.get("name") or "").strip()
    images = src.get("images")
    if not isinstance(images, list):
        images = []
    images = [str(x).strip() for x in images if str(x or "").strip()]
    # 兼容只传单张 img 的旧格式
    legacy_img = str(src.get("img") or "").strip()
    if legacy_img and legacy_img not in images:
        images.insert(0, legacy_img)

    specs = src.get("specs")
    if not isinstance(specs, list):
        specs = []
    clean_specs = []
    for kv in specs:
        if isinstance(kv, (list, tuple)) and len(kv) >= 2:
            k, v = str(kv[0] or "").strip(), str(kv[1] or "").strip()
        elif isinstance(kv, dict):
            k, v = str(kv.get("k") or "").strip(), str(kv.get("v") or "").strip()
        else:
            continue
        if k or v:
            clean_specs.append([k, v])

    try:
        price = float(src.get("price") or 0)
    except (TypeError, ValueError):
        price = 0.0
    if price.is_integer():
        price = int(price)

    product = {
        "id": str(src.get("id") or "").strip(),
        "name": name,
        "tag": str(src.get("tag") or "未分类").strip() or "未分类",
        "price": price,
        "desc": str(src.get("desc") or "").strip(),
        "images": images,
        "img": images[0] if images else "",
        "specs": clean_specs,
        "owner_id": str(src.get("owner_id") or "").strip(),
        "owner_name": str(src.get("owner_name") or "").strip(),
        "views": _to_int(src.get("views")),
        "updated_at": _now(),
    }
    if not product["id"]:
        product["id"] = new_product_id(name)
    if existing and existing.get("created_at"):
        product["created_at"] = existing["created_at"]
    else:
        product["created_at"] = src.get("created_at") or _now()

    # 一律剥离，库存由 公共/inventory.py 在 MySQL 单点维护。
    from 公共 import inventory
    product["skus"] = [
        {"sku_id": d["sku_id"], "name": d["name"], "price": d["price"]}
        for d in inventory.sku_definitions({
            "id": product["id"], "price": price, "skus": src.get("skus"),
        })
    ]
    return product

def list_products(owner_id=None, include_offline=False):
    """商品列表。owner_id 为空返回全部（客户前端）；否则只返回该商户的商品。

    被平台下架的商品默认不返回（顾客看不到、也买不到）；
    商家自己的后台与平台后台传 include_offline=True 时仍可看到（带 offline 标记）。
    """
    conn = _conn()
    try:
        with conn.cursor() as cur:
            if owner_id not in (None, ""):
                cur.execute(
                    f"SELECT {_COLS} FROM `product` WHERE owner_id=%s ORDER BY `seq`",
                    (str(owner_id),),
                )
            else:
                cur.execute(f"SELECT {_COLS} FROM `product` ORDER BY `seq`")
            rows = cur.fetchall() or []
    finally:
        conn.close()

    products = [_row_to_product(r) for r in rows]
    if owner_id in (None, "") and not include_offline:
        from 公共.platform_state import offline_product_ids
        offline = offline_product_ids()
        if offline:
            products = [p for p in products if p["id"] not in offline]
    return products

def get_product(pid, include_offline=False):
    """按 ID 取商品。include_offline=True 时可取到被平台下架的商品（商家/平台用）。"""
    pid = str(pid or "")
    if not pid:
        return None
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_COLS} FROM `product` WHERE id=%s", (pid,))
            row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return None
    if not include_offline:
        from 公共.platform_state import is_product_offline
        if is_product_offline(pid):
            return None
    return _row_to_product(row)

def create_product(body):
    product = normalize_product(body)
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO `product` (`id`, `name`, `tag`, `price`, `desc`, `images`, "
                "`img`, `specs`, `skus`, `owner_id`, `owner_name`, `views`, "
                "`created_at`, `updated_at`) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                _product_params(product),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return product

def update_product(pid, body):
    pid = str(pid or "")
    existing = get_product(pid, include_offline=True)
    if not existing:
        return None
    merged = normalize_product(body, existing=existing)
    merged["id"] = pid
    # 商品归属不允许被改写
    merged["owner_id"] = existing.get("owner_id", "")
    merged["owner_name"] = existing.get("owner_name", "")

    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE `product` SET `name`=%s, `tag`=%s, `price`=%s, `desc`=%s, "
                "`images`=%s, `img`=%s, `specs`=%s, `skus`=%s, `views`=%s, "
                "`updated_at`=%s WHERE `id`=%s",
                (
                    merged["name"], merged["tag"], merged["price"], merged["desc"],
                    _dump(merged["images"]), merged["img"], _dump(merged["specs"]),
                    _dump(merged["skus"]), merged["views"], merged["updated_at"], pid,
                ),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return merged

def delete_product(pid):
    pid = str(pid or "")
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM `product` WHERE `id`=%s", (pid,))
            deleted = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    return bool(deleted)

def list_categories():
    """从现有商品中提取类目（去重、按首次上架顺序）。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT `tag` FROM `product` WHERE `tag` IS NOT NULL AND `tag`<>'' "
                "GROUP BY `tag` ORDER BY MIN(`seq`)"
            )
            rows = cur.fetchall() or []
    finally:
        conn.close()
    return [str(r["tag"]) for r in rows]

def increment_views(pid):
    """商品浏览量 +1，返回新的浏览量；商品不存在返回 None。

    MySQL 单条 UPDATE 自增，天然并发安全，不再需要进程内缓冲。
    """
    pid = str(pid or "")
    if not pid:
        return None
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE `product` SET `views`=`views`+1 WHERE `id`=%s", (pid,))
            if cur.rowcount != 1:
                conn.rollback()
                return None
            cur.execute("SELECT `views` FROM `product` WHERE `id`=%s", (pid,))
            row = cur.fetchone() or {}
        conn.commit()
        return _to_int(row.get("views"))
    finally:
        conn.close()

def resolve_image(filename):
    """返回图片的绝对路径；找不到返回 None。"""
    name = os.path.basename(str(filename or ""))
    if not name:
        return None
    for d in IMAGE_DIRS:
        path = os.path.join(d, name)
        if os.path.isfile(path):
            return path
    return None

def save_image(original_name, data):
    ext = os.path.splitext(str(original_name or ""))[1].lower()
    if ext not in _ALLOWED_EXT:
        ext = ".jpg"
    os.makedirs(UPLOAD_IMAGE_DIR, exist_ok=True)
    stored = "img_%s%s" % (uuid.uuid4().hex[:12], ext)
    with open(os.path.join(UPLOAD_IMAGE_DIR, stored), "wb") as f:
        f.write(data)
    return stored

# 商户 ↔ 顾客 会话
