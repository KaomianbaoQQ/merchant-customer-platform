# -*- coding: utf-8 -*-
"""给「演示小店」批量上架商城商品（带主图、多规格 SKU、初始库存）。

直接复用后端同一套模块（公共.store / 公共.inventory），
因此商品结构与商户后台上架完全一致，跳过 HTTP 鉴权。

用法：
    .venv/bin/python 工具/上架商城商品.py            # 补上缺失的商品（已存在的跳过）
    .venv/bin/python 工具/上架商城商品.py --reset    # 先删掉本脚本上架的商品再重建

商品图放在 商户界面/images/p_*.jpg，由 /images/<文件名> 提供访问。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from 公共 import store, inventory  # noqa: E402
from 公共 import platform_state  # noqa: E402

OWNER_ID = "1"
OWNER_NAME = "演示小店"

# (商品ID, 名称, 类目, 展示价, 主图, 描述, 参数, [(规格名, 价格, 库存), ...])
PRODUCTS = [
    ("P_EARBUDS", "澄音 Air 主动降噪头戴耳机", "数码", 899, "p_earbuds.jpg",
     "42dB 深度降噪，40mm 复合振膜单元，单次续航 40 小时，支持双设备无缝切换。",
     [["降噪深度", "42dB"], ["续航", "40 小时（含充电盒）"], ["连接", "蓝牙 5.3 / 双设备"]],
     [("云白", 899, 26), ("墨黑", 899, 18)]),

    ("P_LAPTOP", "星岚 Book 14 轻薄笔记本", "数码", 5299, "p_laptop.jpg",
     "14 英寸 2.8K 高色域屏，全金属机身仅 1.28kg，双风扇四热管散热，65W PD 快充。",
     [["屏幕", "14 英寸 2.8K 90Hz"], ["重量", "1.28kg"], ["接口", "雷电4 ×2 / USB-A / HDMI"]],
     [("16G+512G 银灰", 5299, 12), ("16G+1T 银灰", 5999, 8), ("32G+1T 深空黑", 7299, 5)]),

    ("P_KEYBOARD", "静白 87 键机械键盘", "数码", 399, "p_keyboard.jpg",
     "87 键紧凑布局，Gasket 结构多层消音，全键热插拔，有线 / 蓝牙 / 2.4G 三模连接。",
     [["配列", "87 键"], ["轴体", "静音红轴"], ["连接", "三模"]],
     [("奶油白 / 静音红轴", 399, 32), ("星空灰 / 静音茶轴", 419, 21)]),

    ("P_MONITOR", "澄光 27 英寸 2K 显示器", "数码", 1099, "p_monitor.jpg",
     "27 英寸 IPS 面板，2560×1440 分辨率，出厂校色 ΔE<2，三面窄边，支持 75×75 壁挂。",
     [["尺寸", "27 英寸"], ["分辨率", "2560×1440"], ["色域", "99% sRGB"]],
     [("2K / 75Hz", 1099, 16), ("2K / 165Hz 电竞版", 1499, 9)]),

    ("P_TUMBLER", "恒温 316 不锈钢保温杯", "家居", 129, "p_tumbler.jpg",
     "316 食品级不锈钢内胆，真空双层锁温，12 小时保温 / 24 小时保冷，一键弹盖单手可开。",
     [["容量", "450ml"], ["材质", "316 不锈钢"], ["保温", "12 小时 ≥55℃"]],
     [("450ml / 雾白", 129, 46), ("600ml / 曜黑", 149, 32)]),

    ("P_MUG", "陶白 手作陶瓷马克杯", "家居", 79, "p_mug.jpg",
     "高温柴烧釉面，每一只纹理都略有不同，380ml 日常容量，可微波、可进洗碗机。",
     [["容量", "380ml"], ["材质", "高温陶瓷"], ["适用", "微波炉 / 洗碗机"]],
     [("380ml / 米白", 79, 60), ("500ml / 米白", 99, 38)]),

    ("P_BEDDING", "舒棉 60 支长绒棉四件套", "家居", 599, "p_bedding.jpg",
     "60 支贡缎长绒棉，活性印染不褪色，被套四角固定带，含被套 / 床单 / 枕套 ×2。",
     [["材质", "60 支长绒棉"], ["工艺", "贡缎活性印染"], ["件数", "四件套"]],
     [("1.5m 床 / 月白", 549, 14), ("1.8m 床 / 月白", 599, 18), ("2.0m 床 / 雾蓝", 649, 11)]),

    ("P_TSHIRT", "云致 纯棉宽松短袖 T 恤", "服饰", 129, "p_tshirt.jpg",
     "新疆长绒棉 32 支双面针织，克重 190g，领口双层罗纹不易变形，男女同款宽松版型。",
     [["面料", "100% 长绒棉"], ["克重", "190g"], ["版型", "宽松直筒"]],
     [("白色 / M", 129, 40), ("白色 / L", 129, 45), ("黑色 / L", 129, 42), ("黑色 / XL", 129, 28)]),

    ("P_BACKPACK", "轻野 城市通勤双肩包", "箱包", 329, "p_backpack.jpg",
     "20L 容量，可放 16 英寸笔记本，防泼水面料，背部透气蜂窝，隐藏式防盗口袋。",
     [["容量", "20L"], ["适配", "16 英寸笔记本"], ["面料", "防泼水尼龙"]],
     [("曜石黑", 329, 26), ("雾霾灰", 329, 17)]),

    ("P_COFFEE", "山见 手冲挂耳咖啡 10 包", "食品", 69, "p_coffee.jpg",
     "云南与埃塞俄比亚豆拼配，下单后现磨充氮锁鲜，冷萃热冲皆宜，单包 10g。",
     [["规格", "10g × 10 包"], ["保质期", "9 个月"], ["冲泡", "冷萃 / 热冲"]],
     [("中度烘焙", 69, 80), ("深度烘焙", 69, 65), ("混合装（各 5 包）", 79, 48)]),

    ("P_CLEANSER", "净研 氨基酸洁面乳", "美妆个护", 89, "p_cleanser.jpg",
     "椰油酰甘氨酸钾配方，pH 5.5 弱酸性，无皂基无香精，敏感肌可用，120g。",
     [["净含量", "120g"], ["pH", "5.5"], ["肤质", "敏感肌适用"]],
     [("120g 单支", 89, 55), ("120g × 2 支装", 159, 30)]),

    ("P_NOTEBOOK", "晨读 A5 横线笔记本", "文具", 29, "p_notebook.jpg",
     "100g 米黄道林纸不洇墨，180° 平摊锁线装订，A5 尺寸 148×210mm，共 160 页。",
     [["尺寸", "A5"], ["页数", "160 页"], ["纸张", "100g 米黄"]],
     [("单本 / 燕麦色", 29, 120), ("三本装（三色）", 79, 60)]),
]

HIDE_PRODUCTS = ("test-20261112153420",)  # 早期占位商品，公网展示时下架


def guess_sku_id(product_id, sku_name):
    """按 公共/inventory.sku_definitions 的派生规则反查 sku_id。"""
    for d in inventory.sku_definitions({"id": product_id, "skus": [{"name": sku_name}]}):
        return d["sku_id"]
    return ""


def main():
    existing = {p.get("id"): p for p in store.list_products(include_offline=True)}
    created, updated, skipped = 0, 0, 0
    for pid, name, tag, price, img, desc, specs, skus in PRODUCTS:
        payload = {
            "id": pid, "name": name, "tag": tag, "price": price, "desc": desc,
            "specs": specs, "images": [img],
            "skus": [{"name": n, "price": p} for n, p, _ in skus],
            "owner_id": OWNER_ID, "owner_name": OWNER_NAME,
        }
        if pid in existing:
            # 只补图与描述，不覆盖已有销量 / 浏览 / 上下架状态
            old = existing[pid]
            if not old.get("images") and not old.get("img"):
                store.update_product(pid, {"images": [img]})
                updated += 1
            else:
                skipped += 1
            product = store.get_product(pid, include_offline=True) or old
        else:
            product = store.create_product(payload)
            created += 1

        stocks = {}
        for n, p, qty in skus:
            sid = guess_sku_id(pid, n)
            if sid:
                stocks[sid] = qty
        ok, msg, defs = inventory.sync_skus(product, stocks)
        print(f"{'✓' if ok else '✗'} {pid} {name}  SKU {len(defs)} 个 {'' if ok else msg}")

    for pid in HIDE_PRODUCTS:
        if pid in existing:
            platform_state.set_product_offline(pid, True, reason="早期占位商品")

    print("\n=== 商城商品总览 ===")
    rows = inventory.stock_rows()
    by_sku = {sid: r for pid_rows in rows.values() for sid, r in pid_rows.items()}
    total, sku_total, stock_total = 0, 0, 0
    for p in store.list_products(include_offline=False):
        total += 1
        parts = []
        for d in p.get("skus") or []:
            r = by_sku.get(d["sku_id"]) or {}
            sku_total += 1
            stock_total += int(r.get("stock", 0))
            parts.append(f"{d['name']} ¥{d['price']} 存{r.get('stock', 0)}")
        print(f"{total:2d}. [{p.get('tag')}] {p['name']} —— " + " / ".join(parts))
    print(f"\n新增 {created}，补图 {updated}，跳过 {skipped}；"
          f"在售商品 {total} 个 / SKU {sku_total} 个 / 总库存 {stock_total} 件。")


if __name__ == "__main__":
    main()
