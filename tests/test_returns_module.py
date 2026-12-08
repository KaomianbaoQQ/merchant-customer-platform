"""退换货分包（售后/return_flow/）与 售后/returns.py 门面回归测试。"""
from datetime import datetime, timedelta

from 售后 import returns as returns_facade
from 售后.return_flow import crud, ledger, merchant_arbitration, schema, state


def test_returns_facade_reexports_all_submodules():
    assert returns_facade.ensure_return_table is schema.ensure_return_table
    assert returns_facade.check_return_eligibility is state.check_return_eligibility
    assert returns_facade.record_refund_ledger is ledger.record_refund_ledger
    assert returns_facade.create_return is crud.create_return
    assert returns_facade.resolve_arbitration is merchant_arbitration.resolve_arbitration


def test_images_json_roundtrip():
    raw = state._images_to_json(["/images/a.jpg", " ", "/images/b.png"])
    assert state._parse_images(raw) == ["/images/a.jpg", "/images/b.png"]
    assert state._parse_images("") == []
    assert state._parse_images("/images/legacy.jpg") == ["/images/legacy.jpg"]


def test_refund_transitions_and_next_status():
    assert state.next_refund_status("requested") == "returning"
    assert state.next_refund_status("returning") == "delivering"
    assert state.next_refund_status("delivering") == "received"
    assert state.next_refund_status("received") == "refunded"
    assert state.next_refund_status("refunded") == "refunded"

    for terminal in ("refunded", "done", "cancelled"):
        assert schema.REFUND_TRANSITIONS[terminal] == set()


def test_compute_return_status_dynamic_completion():
    past = datetime.now() - timedelta(minutes=5)
    future = datetime.now() + timedelta(hours=1)

    # 退货运输中且已超预计到仓时间 -> done
    st, _text = state.compute_return_status({
        "type": "return", "status": "shipping", "estimated_arrival": past,
    })
    assert st == "done"

    # 换货运输中且已超预计到仓时间 -> received（等商家重发）
    st_ex, _text_ex = state.compute_return_status({
        "type": "exchange", "status": "shipping", "estimated_arrival": past,
    })
    assert st_ex == "received"

    # 未到仓仍为 shipping
    st_mid, _ = state.compute_return_status({
        "type": "return", "status": "shipping", "estimated_arrival": future,
    })
    assert st_mid == "shipping"


def test_check_return_eligibility_rules():
    # 未发货订单：不允许换货，允许退款与退货
    unshipped = {"waybill": "", "address": "北京市朝阳区"}
    ok_ex, _step, _text, msg_ex, _rec, _at = state.check_return_eligibility(unshipped, "exchange")
    assert ok_ex is False and "换货" in msg_ex
    assert state.check_return_eligibility(unshipped, "refund")[0] is True
    assert state.check_return_eligibility(unshipped, "return")[0] is True

    # 已真实签收（delivered_at 在 2 分钟前）：5 分钟退货窗内允许
    recent_delivered = {
        "waybill": "1234567",
        "delivered_at": datetime.now() - timedelta(minutes=2),
    }
    assert state.actually_received(recent_delivered) is True
    assert state.check_return_eligibility(recent_delivered, "return")[0] is True

    # 已真实签收超过 30 分钟：超退货/换货窗，但仍允许退款
    old_delivered = {
        "waybill": "1234567",
        "delivered_at": datetime.now() - timedelta(minutes=30),
    }
    assert state.check_return_eligibility(old_delivered, "return")[0] is False
    assert state.check_return_eligibility(old_delivered, "exchange")[0] is False
    assert state.check_return_eligibility(old_delivered, "refund")[0] is True
