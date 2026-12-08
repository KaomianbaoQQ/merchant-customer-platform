"""鉴权令牌、全站准入控制、登出缓存清理与异步审计落库测试。"""
import time
from unittest.mock import patch

from 公共 import admin_auth, user_auth
from 后端 import access_control
from 后端.routes import cluster as cluster_mod


def test_customer_token_issue_verify_and_revoke():
    user = {"id": "42", "name": "测试顾客", "age": 25, "sex": "男"}
    with patch("售后.user.get_user", return_value=user):
        token = user_auth.issue_customer_token(user)
        assert token.startswith("kb1.")
        verified = user_auth.verify_customer_token(token)
        assert verified is not None and verified["id"] == "42"

        # 篡改签名必须失败
        bad_token = token[:-1] + ("0" if token[-1] != "0" else "1")
        assert user_auth.verify_customer_token(bad_token) is None

        # 吊销后失效
        assert user_auth.revoke_customer_token(token) is True
        assert user_auth.verify_customer_token(token) is None


def test_admin_token_lifecycle():
    token = admin_auth.issue_token({"id": "admin", "name": "平台管理员"})
    assert admin_auth.verify_token(token)["id"] == "admin"
    assert admin_auth.revoke_token(token) is True
    assert admin_auth.verify_token(token) is None


def test_access_control_blocks_unauthenticated_and_wrong_roles(client):
    # 未登录访问受保护接口 -> 401
    r = client.get("/api/orders")
    assert r.status_code == 401
    assert r.get_json()["code"] == "NO_AUTH"

    # 顾客访问平台/商户接口 -> 403
    with patch.object(access_control, "resolve_identity",
                      return_value={"role": "customer", "id": "10", "name": "c"}):
        assert client.get("/api/platform/overview").status_code == 403
        assert client.get("/api/merchant/me").status_code == 403

    # 未审核商户访问商户接口 -> 403 PENDING_REVIEW
    with patch.object(access_control, "resolve_identity",
                      return_value={"role": "merchant", "id": "m1", "name": "店1", "status": "pending"}):
        r_pending = client.get("/api/merchant/me")
        assert r_pending.status_code == 403
        assert r_pending.get_json()["code"] == "PENDING_REVIEW"


def test_rate_limit_returns_429(client):
    with patch.object(access_control, "cfg", side_effect=lambda k: 2 if k == "login_per_minute" else access_control._DEFAULTS[k]), \
         patch("后端.routes.auth.verify_user_by_name", return_value=(False, None, "密码错误")):
        r1 = client.post("/api/login", json={"name": "u", "password": "wrong"})
        r2 = client.post("/api/login", json={"name": "u", "password": "wrong"})
        r3 = client.post("/api/login", json={"name": "u", "password": "wrong"})
        assert r1.status_code == 401
        assert r2.status_code == 401
        assert r3.status_code == 429
        assert r3.get_json()["code"] == "RATE_LIMITED"


def test_logout_clears_identity_cache(client):
    with access_control._lock:
        access_control._ID_CACHE["kb1.test.tok"] = ({"role": "customer", "id": "1", "name": "u"}, time.time() + 60)
        access_control._ID_CACHE["merch-tok"] = ({"role": "merchant", "id": "m1", "name": "m", "status": "approved"}, time.time() + 60)
        access_control._ID_CACHE["admin-tok"] = ({"role": "admin", "id": "admin", "name": "a"}, time.time() + 60)

    with patch("后端.routes.merchant.logout_merchant"), \
         patch("后端.routes.platform.revoke_token"):
        client.post("/api/logout", headers={"Authorization": "Bearer kb1.test.tok"})
        client.post("/api/merchant/logout", headers={"Authorization": "Bearer merch-tok"})
        client.post("/api/platform/logout", headers={"Authorization": "Bearer admin-tok"})

    with access_control._lock:
        assert "kb1.test.tok" not in access_control._ID_CACHE
        assert "merch-tok" not in access_control._ID_CACHE
        assert "admin-tok" not in access_control._ID_CACHE


def test_cluster_ignores_query_token(app):
    with app.test_request_context("/api/platform/cluster?token=secret_in_url"):
        assert cluster_mod._token_from_request() == ""
    with app.test_request_context("/api/platform/cluster", headers={"Authorization": "Bearer header_tok"}):
        assert cluster_mod._token_from_request() == "header_tok"


def test_audit_writer_batches_without_blocking_request(app):
    flushed = []
    with patch.object(access_control, "_flush_audit_batch", side_effect=lambda b: flushed.extend(b)), \
         patch.object(access_control, "_ensure_audit_worker"):
        with app.test_client() as c:
            r = c.get("/api/regions?province=北京市")
            assert r.status_code == 200
        access_control.flush_audit()
        assert len(flushed) >= 1
        assert any(row[5] == "/api/regions" for row in flushed)
