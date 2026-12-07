"""下单接口、异步状态归属校验与轻量健康检查测试。"""
from unittest.mock import patch

from 公共 import async_orders, stock_cache
from 后端 import access_control
from 后端.routes import health as health_mod


def _valid_order_payload():
    return {
        "province": "北京市",
        "city": "北京市",
        "district": "朝阳区",
        "detail": "建国路 88 号",
        "receiver_name": "张三",
        "phone": "13800138000",
        "items": [{"name": "测试商品", "product_id": "P1", "qty": 1}],
    }


def test_health_probe_ok_and_503_when_mysql_down(client):
    with patch.object(health_mod, "_check_mysql", return_value=(True, "ok")), \
         patch.object(health_mod, "_check_redis", return_value=(True, "disabled")), \
         patch.object(health_mod, "_check_mongo", return_value=(True, "ok")):
        r = client.get("/api/health")
        assert r.status_code == 200
        body = r.get_json()
        assert body == {"ok": True, "mysql": "ok", "redis": "disabled", "mongo": "ok"}

    # 清缓存后模拟 MySQL 宕机 -> 503
    with health_mod._CACHE_LOCK:
        health_mod._CACHE_AT = 0.0
        health_mod._CACHE_BODY = None
    with patch.object(health_mod, "_check_mysql", return_value=(False, "conn refused")), \
         patch.object(health_mod, "_check_redis", return_value=(True, "disabled")), \
         patch.object(health_mod, "_check_mongo", return_value=(True, "ok")):
        r_down = client.get("/api/health")
        assert r_down.status_code == 503
        assert r_down.get_json()["ok"] is False


def test_checkout_validation_and_offline_block(client):
    with patch.object(access_control, "resolve_identity", return_value={"role": "customer", "id": "1", "name": "u"}), \
         patch("后端.routes.orders.resolve_user", return_value={"id": "1", "name": "u", "is_admin": False}):
        # 空购物袋 -> 400
        bad = _valid_order_payload()
        bad["items"] = []
        with patch("后端.routes.orders.validate_region", return_value=(True, "")):
            assert client.post("/api/orders", json=bad).status_code == 400

        # 非法手机号 -> 400
        bad_phone = _valid_order_payload()
        bad_phone["phone"] = "abc"
        with patch("后端.routes.orders.validate_region", return_value=(True, "")):
            assert client.post("/api/orders", json=bad_phone).status_code == 400

        # 已下架商品 -> 409
        with patch("后端.routes.orders.validate_region", return_value=(True, "")), \
             patch("公共.platform_state.offline_product_ids", return_value={"P1"}):
            r_off = client.post("/api/orders", json=_valid_order_payload())
            assert r_off.status_code == 409
            assert "P1" in r_off.get_json()["offline"]


def test_checkout_async_success_and_fallback_without_ping(client):
    with patch.object(access_control, "resolve_identity", return_value={"role": "customer", "id": "1", "name": "u"}), \
         patch("后端.routes.orders.resolve_user", return_value={"id": "1", "name": "u", "is_admin": False}), \
         patch("后端.routes.orders.validate_region", return_value=(True, "")), \
         patch("公共.platform_state.offline_product_ids", return_value=set()), \
         patch("公共.inventory.normalize_order_items", return_value=(True, "", [{"sku_id": "S1", "qty": 1}])), \
         patch.object(stock_cache, "available") as mock_avail:

        # 异步成功 -> 202，不调用 available()
        with patch.object(async_orders, "settings", return_value={"enabled": True, "fallback_to_sync": True, "poll_interval_ms": 800}), \
             patch.object(async_orders, "submit", return_value=(True, "queued", "A999")):
            r = client.post("/api/orders", json=_valid_order_payload())
            assert r.status_code == 202
            data = r.get_json()
            assert data["request_id"] == "A999" and data["poll_url"] == "/api/orders/async/A999"
            assert not mock_avail.called

        # 库存不足 -> 409，不回退同步
        with patch.object(async_orders, "settings", return_value={"enabled": True, "fallback_to_sync": True, "poll_interval_ms": 800}), \
             patch.object(async_orders, "submit", return_value=(False, "SKU S1 库存不足：需要 1 件，当前可售 0 件", "A998")):
            r_short = client.post("/api/orders", json=_valid_order_payload())
            assert r_short.status_code == 409

        # 缓存不可用 + fallback_to_sync=True -> 自动回退同步下单
        with patch.object(async_orders, "settings", return_value={"enabled": True, "fallback_to_sync": True, "poll_interval_ms": 800}), \
             patch.object(async_orders, "submit", return_value=(False, "库存缓存不可用：conn refused", "A997")), \
             patch("后端.routes.orders.create_checkout_orders", return_value=(True, "下单成功", ["ORD-1"])) as mock_sync, \
             patch("公共.behavior.record"):
            r_fb = client.post("/api/orders", json=_valid_order_payload())
            assert r_fb.status_code == 200
            assert r_fb.get_json()["order_ids"] == ["ORD-1"]
            assert mock_sync.called


def test_async_order_status_idor_protection(client):
    state = {"request_id": "A500", "status": "done", "user_id": "100", "order_ids": ["O1"]}
    with patch.object(async_orders, "get_status", return_value=state):
        # 未登录 -> 401
        assert client.get("/api/orders/async/A500").status_code == 401

        # 他人查询 -> 403
        with patch.object(access_control, "resolve_identity", return_value={"role": "customer", "id": "200", "name": "other"}), \
             patch("后端.routes.orders.resolve_user", return_value={"id": "200", "name": "other", "is_admin": False}):
            assert client.get("/api/orders/async/A500").status_code == 403

        # 本人查询 -> 200
        with patch.object(access_control, "resolve_identity", return_value={"role": "customer", "id": "100", "name": "owner"}), \
             patch("后端.routes.orders.resolve_user", return_value={"id": "100", "name": "owner", "is_admin": False}):
            r_own = client.get("/api/orders/async/A500")
            assert r_own.status_code == 200 and r_own.get_json()["order_ids"] == ["O1"]

        # 管理员查询 -> 200
        with patch.object(access_control, "resolve_identity", return_value={"role": "admin", "id": "admin", "name": "admin"}), \
             patch("后端.routes.orders.resolve_user", return_value={"id": "admin", "name": "admin", "is_admin": True}):
            assert client.get("/api/orders/async/A500").status_code == 200
