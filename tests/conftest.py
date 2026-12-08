"""Pytest 公共夹具：确保测试隔离、不污染真实数据库与进程内限流/身份缓存。"""
import os
import sys
from unittest.mock import patch

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@pytest.fixture()
def app():
    from 后端.app import create_app
    from 后端 import access_control
    from 后端.routes import health as health_mod

    # 清理进程内缓存与限流计数，保证每个测试用例独立
    with access_control._lock:
        access_control._ID_CACHE.clear()
        access_control._RATE.clear()
    with health_mod._CACHE_LOCK:
        health_mod._CACHE_AT = 0.0
        health_mod._CACHE_BODY = None

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    return flask_app


@pytest.fixture()
def client(app):
    # 默认屏蔽测试请求的审计落库，避免无意义的测试日志写入本地 MySQL；
    # 专门测试审计落库的用例会显式验证 write_audit / _flush_audit_batch。
    with patch("后端.access_control.write_audit"):
        with app.test_client() as c:
            yield c
