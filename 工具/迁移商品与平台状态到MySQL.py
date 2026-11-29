"""一次性迁移：把 商户界面/products.json 与 platform_state.json 导入 MySQL。

背景：商品与平台管控状态原先各存一份 JSON，所有读写都要抢全局文件锁并整份重写，
8 并发下列表接口 p50 15 秒；文件一旦读坏还会被当成空数据（商品/余额/罚款消失）。
迁移后 公共/store.py 与 公共/platform_state.py 全部改为 MySQL，JSON 不再参与运行。

用法（在 app 容器内执行，能连到 mysql 服务）：
    python 工具/迁移商品与平台状态到MySQL.py            # 空表时导入并校验
    python 工具/迁移商品与平台状态到MySQL.py --reset    # 清空这 6 张表后重新导入

脚本可重复执行：默认发现目标表已有数据会直接退出，避免重复插入罚款/流水。
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from decimal import Decimal

from 公共 import platform_state, store
from 公共.db_config import get_conn

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MERCHANT_DIR = os.environ.get("KB_DATA_DIR") or os.path.join(ROOT_DIR, "商户界面")
PRODUCTS_FILE = os.path.join(MERCHANT_DIR, "products.json")
STATE_FILE = os.path.join(MERCHANT_DIR, "platform_state.json")

PRODUCT_SQL = (
    "INSERT INTO `product` (`id`, `name`, `tag`, `price`, `desc`, `images`, `img`, "
    "`specs`, `skus`, `owner_id`, `owner_name`, `views`, `created_at`, `updated_at`) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
TABLES = ("product", "platform_merchant_state", "platform_product_state",
          "platform_fine", "merchant_wallet", "merchant_ledger")

def _load_json(path, default):
    if not os.path.isfile(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def _dump(value, fallback):
    return json.dumps(value if value is not None else fallback, ensure_ascii=False)

def _dt(value):
    """空字符串 → NULL；其余原样交给 MySQL 解析 DATETIME。"""
    value = str(value or "").strip()
    return value or None

def _money(value):
    try:
        return Decimal(str(value if value not in (None, "") else 0))
    except Exception:
        return Decimal("0")

def _table_counts(cur):
    counts = {}
    for t in TABLES:
        cur.execute(f"SELECT COUNT(*) AS n FROM `{t}`")
        counts[t] = int((cur.fetchone() or {}).get("n") or 0)
    return counts

def _reset(cur):
    for t in TABLES:
        cur.execute(f"TRUNCATE TABLE `{t}`")

def _import_products(cur, products):
    inserted, skipped = 0, 0
    for p in products:
        if not isinstance(p, dict) or not str(p.get("id") or "").strip():
            skipped += 1
            continue
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            cur.execute(PRODUCT_SQL, (
                str(p["id"]), str(p.get("name") or ""), str(p.get("tag") or "未分类"),
                _money(p.get("price")), str(p.get("desc") or ""),
                _dump(p.get("images"), []), str(p.get("img") or ""),
                _dump(p.get("specs"), []), _dump(p.get("skus"), []),
                str(p.get("owner_id") or ""), str(p.get("owner_name") or ""),
                int(p.get("views") or 0),
                _dt(p.get("created_at")) or now, _dt(p.get("updated_at")) or now,
            ))
            inserted += 1
        except Exception as e:
            skipped += 1
            print(f"  ⚠️ 跳过商品 {p.get('id')}：{e}")
    return inserted, skipped

def _import_state(cur, state):
    merchants = state.get("merchants") if isinstance(state.get("merchants"), dict) else {}
    items = state.get("products") if isinstance(state.get("products"), dict) else {}
    fines = state.get("fines") if isinstance(state.get("fines"), list) else []
    balances = state.get("balances") if isinstance(state.get("balances"), dict) else {}
    ledger = state.get("ledger") if isinstance(state.get("ledger"), list) else []

    for mid, item in merchants.items():
        item = item if isinstance(item, dict) else {}
        cur.execute(
            "INSERT INTO `platform_merchant_state` "
            "(`merchant_id`, `disabled`, `muted_until`, `muted_days`, "
            "`disabled_offline_pids`, `update_time`) VALUES (%s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE `disabled`=VALUES(`disabled`), "
            "`muted_until`=VALUES(`muted_until`), `muted_days`=VALUES(`muted_days`), "
            "`disabled_offline_pids`=VALUES(`disabled_offline_pids`), "
            "`update_time`=VALUES(`update_time`)",
            (str(mid), bool(item.get("disabled")), _dt(item.get("muted_until")),
             int(item.get("muted_days") or 0),
             _dump(item.get("disabled_offline_pids"), []),
             _dt(item.get("update_time"))),
        )

    for pid, item in items.items():
        item = item if isinstance(item, dict) else {}
        if not item.get("offline"):
            continue
        cur.execute(
            "INSERT INTO `platform_product_state` (`product_id`, `offline`, `reason`, `time`) "
            "VALUES (%s, 1, %s, %s) ON DUPLICATE KEY UPDATE `offline`=1, "
            "`reason`=VALUES(`reason`), `time`=VALUES(`time`)",
            (str(pid), str(item.get("reason") or ""), _dt(item.get("time"))),
        )

    for f in fines:
        f = f if isinstance(f, dict) else {}
        cur.execute(
            "INSERT INTO `platform_fine` "
            "(`merchant_id`, `merchant_name`, `amount`, `reason`, `time`) "
            "VALUES (%s, %s, %s, %s, %s)",
            (str(f.get("merchant_id") or ""), str(f.get("merchant_name") or ""),
             _money(f.get("amount")), str(f.get("reason") or ""), _dt(f.get("time"))),
        )

    for mid, item in balances.items():
        item = item if isinstance(item, dict) else {}
        cur.execute(
            "INSERT INTO `merchant_wallet` "
            "(`merchant_id`, `balance`, `total_revenue`, `total_fine`) VALUES (%s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE `balance`=VALUES(`balance`), "
            "`total_revenue`=VALUES(`total_revenue`), `total_fine`=VALUES(`total_fine`)",
            (str(mid), _money(item.get("balance")),
             _money(item.get("total_revenue")), _money(item.get("total_fine"))),
        )

    for x in ledger:
        x = x if isinstance(x, dict) else {}
        cur.execute(
            "INSERT INTO `merchant_ledger` "
            "(`merchant_id`, `type`, `amount`, `ref`, `note`, `time`) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (str(x.get("merchant_id") or ""), str(x.get("type") or ""),
             _money(x.get("amount")), str(x.get("ref") or ""),
             str(x.get("note") or ""), _dt(x.get("time"))),
        )

    return len(merchants), sum(1 for i in items.values()
                               if isinstance(i, dict) and i.get("offline")), \
        len(fines), len(balances), len(ledger)

def _verify(cur, products, state):
    problems = []
    cur.execute("SELECT COUNT(*) AS n FROM `product`")
    got = int((cur.fetchone() or {}).get("n") or 0)
    if got != len(products):
        problems.append(f"商品条数不一致：JSON {len(products)} / MySQL {got}")

    fines = state.get("fines") if isinstance(state.get("fines"), list) else []
    cur.execute("SELECT COUNT(*) AS n, COALESCE(SUM(`amount`), 0) AS total FROM `platform_fine`")
    row = cur.fetchone() or {}
    want_total = sum(_money(f.get("amount")) for f in fines if isinstance(f, dict))
    if int(row.get("n") or 0) != len(fines):
        problems.append(f"罚款条数不一致：JSON {len(fines)} / MySQL {row.get('n')}")
    if _money(row.get("total")) != want_total:
        problems.append(f"罚款金额不一致：JSON {want_total} / MySQL {row.get('total')}")

    balances = state.get("balances") if isinstance(state.get("balances"), dict) else {}
    for mid, item in balances.items():
        item = item if isinstance(item, dict) else {}
        cur.execute(
            "SELECT `balance`, `total_revenue`, `total_fine` FROM `merchant_wallet` "
            "WHERE `merchant_id`=%s", (str(mid),),
        )
        got_item = cur.fetchone() or {}
        for key in ("balance", "total_revenue", "total_fine"):
            if _money(got_item.get(key)) != _money(item.get(key)):
                problems.append(
                    f"商家 {mid} 的 {key} 不一致：JSON {_money(item.get(key))} / "
                    f"MySQL {_money(got_item.get(key))}"
                )
    return problems

def main():
    reset = "--reset" in sys.argv
    ok, msg = store.ensure_tables()
    ok2, msg2 = platform_state.ensure_tables()
    if not (ok and ok2):
        print(f"❌ 建表失败：{msg if not ok else ''} {msg2 if not ok2 else ''}")
        return 1

    products = _load_json(PRODUCTS_FILE, [])
    state = _load_json(STATE_FILE, {})
    if not isinstance(products, list):
        print(f"❌ {PRODUCTS_FILE} 不是数组，无法迁移")
        return 1
    if not isinstance(state, dict):
        state = {}

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            before = _table_counts(cur)
            if any(before.values()):
                if not reset:
                    print("❌ 目标表已有数据，已停止（避免重复插入罚款/流水）：")
                    for t, n in before.items():
                        if n:
                            print(f"    {t:<24} {n} 行")
                    print("如需清空后重导，请加 --reset 参数。")
                    return 1
                _reset(cur)
                print("已清空 6 张目标表（--reset）")

            n_products, skipped = _import_products(cur, products)
            m, p_offline, n_fines, n_balances, n_ledger = _import_state(cur, state)
            problems = _verify(cur, products, state)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    print("=" * 60)
    print(f"来源：{PRODUCTS_FILE}")
    print(f"     {STATE_FILE}")
    print(f"商品       导入 {n_products} 条，跳过 {skipped} 条")
    print(f"商家状态   {m} 条；商品下架 {p_offline} 条")
    print(f"罚款       {n_fines} 条；钱包 {n_balances} 个；流水 {n_ledger} 条")
    if problems:
        print("❌ 校验失败：")
        for p in problems:
            print("    " + p)
        return 1
    print("✅ 校验通过：条数与金额完全一致")
    return 0

if __name__ == "__main__":
    sys.exit(main())
