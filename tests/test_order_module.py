"""订单分包（售后/orders/）与 售后/order.py 门面回归测试。"""
from datetime import datetime, timedelta
from unittest.mock import patch

from 售后 import order as order_facade
from 售后.orders import helpers, checkout, merchant_ops, schema


def test_order_facade_reexports_all_submodules():
    assert order_facade.ensure_tables is schema.ensure_tables
    assert order_facade.parse_ops_payload is helpers.parse_ops_payload
    assert order_facade.create_checkout_orders is checkout.create_checkout_orders
    assert order_facade.ship_orders is merchant_ops.ship_orders
    assert order_facade.cancel_order is merchant_ops.cancel_order


def test_goods_qty_and_waybill_helpers():
    assert helpers.split_goods_qty("无线耳机 x3") == ("无线耳机", 3)
    assert helpers.split_goods_qty("机械键盘 × 2") == ("机械键盘", 2)
    assert helpers.split_goods_qty("纯商品名") == ("纯商品名", None)
    assert helpers._gen_id().startswith("ORD")

    assert helpers.base_goodsname("无线耳机 x3") == "无线耳机"
    assert helpers.effective_quantity({"goodsname": "无线耳机 x3", "quantity": 0}) == 3
    assert helpers.effective_quantity({"goodsname": "纯商品名", "quantity": 4}) == 4

    assert helpers.normalize_waybill("1234567") == "1234567"
    assert helpers.normalize_waybill("  ") == ""
    assert helpers.normalize_waybill(None) == ""


def test_order_status_computation():
    now = datetime.now()
    # 结算订单未发货 -> (0, 待发货)
    assert helpers.order_status({"waybill": "", "address": "北京市朝阳区"}) == (0, "待发货")
    # 历史无地址无运单记录 -> (4, 已签收)
    assert helpers.order_status({"waybill": ""}) == (4, "已签收")
    # 已发货且带物流预计送达
    step, text = helpers.order_status(
        {
            "waybill": "1234567",
            "shipped_at": now - timedelta(hours=1),
            "estimated_arrival": now + timedelta(hours=5),
        }
    )
    assert step in (1, 2, 3) and text in ("已发货", "运输中", "派送中")
    # 超过预计送达 -> 已签收
    assert helpers.order_status(
        {
            "waybill": "1234567",
            "shipped_at": now - timedelta(hours=10),
            "estimated_arrival": now - timedelta(hours=1),
        }
    ) == (4, "已签收")


def test_parse_ops_payload_handles_markdown_fence_and_multi_ids():
    raw = '```json\n{"ops": [{"operate": "delete", "delete_id": "O1, O2"}]}\n```'
    ops, err = helpers.parse_ops_payload(raw)
    assert err is None
    assert len(ops) == 2
    assert [op["delete_id"] for op in ops] == ["O1", "O2"]


def test_execute_ops_rejects_unknown_operation():
    with patch.object(checkout, "ensure_tables", return_value=(True, "ok")):
        results = checkout.execute_ops(
            [{"operate": "drop_table"}],
            user_name="u",
            user_id="10",
            user_role="user",
        )
        assert len(results) == 1
        assert results[0]["success"] is False
        assert "不支持的操作类型" in results[0]["message"]
