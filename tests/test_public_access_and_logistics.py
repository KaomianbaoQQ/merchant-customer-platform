"""公网访问隔离（public_access）与物流状态机/运单号生成测试。"""
from datetime import datetime, timedelta

from 后端 import public_access
from 物流.status import compute_status
from 物流.waybill import generate_7digit


def test_public_access_blocks_private_paths_from_external(client):
    cf_headers = {"Cf-Connecting-Ip": "203.0.113.10", "Cf-Ray": "test-ray"}
    # 外网访问商户/平台页面与接口一律 403
    for path in ("/merchant", "/platform", "/entry", "/api/merchant/me", "/api/platform/overview"):
        r = client.get(path, headers=cf_headers)
        assert r.status_code == 403, (path, r.status_code)

    # 外网访问顾客公开健康检查放行
    assert public_access.allow_public("/api/health") is True
    assert public_access.allow_public("/api/products") is True
    assert public_access.allow_public("/") is True


def test_client_ip_ignores_untrusted_xff_by_default(app):
    with app.test_request_context(
        "/api/health",
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Forwarded-For": "8.8.8.8"},
    ):
        assert public_access.client_ip() == "127.0.0.1"

    with app.test_request_context(
        "/api/health",
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
        headers={"Cf-Connecting-Ip": "198.51.100.23", "X-Forwarded-For": "8.8.8.8"},
    ):
        assert public_access.client_ip() == "198.51.100.23"


def test_logistics_compute_status_all_stages():
    base = datetime(2026, 12, 7, 10, 0, 0)
    eta = base + timedelta(hours=10)

    # 未发货
    assert compute_status(None, None, now=base) == (0, "待发货")
    # 刚发货（< 15%）
    assert compute_status(base, eta, now=base + timedelta(minutes=30)) == (1, "已发货")
    # 运输中
    assert compute_status(base, eta, now=base + timedelta(hours=5)) == (2, "运输中")
    # 派送中（剩余 <= 1 小时）
    assert compute_status(base, eta, now=eta - timedelta(minutes=30)) == (3, "派送中")
    # 已签收（>= 预计送达）
    assert compute_status(base, eta, now=eta) == (4, "已签收")


def test_generate_7digit_waybill_range():
    wb = generate_7digit(1001, "北京市朝阳区建国路88号")
    assert isinstance(wb, int)
    assert 0 <= wb <= 9_999_999
