"""异步下单与独立库存缓存单元测试（纯 Mock Redis，不依赖外部 Redis 服务）。"""
from unittest.mock import MagicMock, patch

from 公共 import async_orders, stock_cache


def test_pairs_aggregates_duplicate_skus():
    lines = [
        {"sku_id": "SKU-A", "qty": 2},
        {"sku_id": "SKU-B", "qty": 1},
        {"sku_id": "SKU-A", "qty": 3},
        {"sku_id": "", "qty": 5},
        {"sku_id": "SKU-C", "qty": 0},
    ]
    assert stock_cache._pairs(lines) == ["SKU-A", "5", "SKU-B", "1"]


def test_reserve_lua_has_no_os_time_and_checks_idempotency():
    assert "os.time" not in stock_cache._RESERVE_LUA
    assert "redis.call('EXISTS', rkey) == 1" in stock_cache._RESERVE_LUA
    assert "redis.call('ZADD', expKey" in stock_cache._RESERVE_LUA
    assert "redis.call('ZREM', expKey, rid)" in stock_cache._FINISH_LUA


def test_reserve_success_duplicate_and_insufficient():
    mock_r = MagicMock()
    with patch.object(stock_cache, "get_redis", return_value=mock_r):
        # 成功预占
        mock_r.eval.return_value = [1, "", 0, 0]
        ok, msg = stock_cache.reserve("A100", [{"sku_id": "S1", "qty": 2}], ttl_seconds=120)
        assert ok is True and msg == "库存已预占"
        args = mock_r.eval.call_args[0]
        assert args[1] == 3
        assert args[4] == stock_cache.RESV_EXP_KEY
        assert args[6] == "120"
        assert args[7] == "A100"

        # 并发重入返回 duplicate
        mock_r.eval.return_value = [2, "", 0, 0]
        ok, msg = stock_cache.reserve("A100", [{"sku_id": "S1", "qty": 2}])
        assert ok is True and msg == "duplicate"

        # 库存不足
        mock_r.eval.return_value = [0, "S1", 1, 5]
        ok, msg = stock_cache.reserve("A101", [{"sku_id": "S1", "qty": 5}])
        assert ok is False and "库存不足" in msg and "S1" in msg


def test_async_submit_duplicate_does_not_double_enqueue():
    with patch.object(async_orders, "exists", return_value=False), \
         patch.object(stock_cache, "reserve", return_value=(True, "duplicate")), \
         patch.object(async_orders, "get_status", return_value={"status": "queued", "request_id": "A200"}), \
         patch.object(async_orders, "enqueue") as mock_enq:
        ok, res, rid = async_orders.submit({"request_id": "A200", "lines": [{"sku_id": "S1", "qty": 1}]})
        assert ok is True
        assert rid == "A200"
        assert isinstance(res, dict) and res["duplicate"] is True
        assert not mock_enq.called


def test_async_submit_enqueue_failure_releases_reservation():
    with patch.object(async_orders, "exists", return_value=False), \
         patch.object(stock_cache, "reserve", return_value=(True, "库存已预占")), \
         patch.object(async_orders, "set_status"), \
         patch.object(async_orders, "enqueue", return_value=(False, "订单队列投递失败：boom")), \
         patch.object(stock_cache, "release") as mock_release:
        ok, msg, _rid = async_orders.submit({"request_id": "A201", "lines": [{"sku_id": "S1", "qty": 1}]})
        assert ok is False and "投递失败" in msg
        mock_release.assert_called_once_with("A201")


def test_release_claim_uses_atomic_lua():
    mock_r = MagicMock()
    mock_r.eval.return_value = 1
    with patch.object(stock_cache, "get_redis", return_value=mock_r):
        assert async_orders.release_claim("A300", "worker-1") is True
        args = mock_r.eval.call_args[0]
        assert args[1] == 1
        assert args[2] == async_orders.CLAIM_PREFIX + "A300"
        assert args[3] == "worker-1"


def test_snapshot_uses_product_index_pipeline_without_scan():
    mock_r = MagicMock()
    mock_r.exists.return_value = 1
    pipe_smembers = MagicMock()
    pipe_smembers.execute.return_value = [{"S1", "S2"}]
    pipe_hgetall = MagicMock()
    pipe_hgetall.execute.return_value = [
        {"sku_id": "S1", "product_id": "P1", "sku_name": "红", "price": "10", "stock": "10", "locked": "1", "sold": "0", "available": "9"},
        {"sku_id": "S2", "product_id": "P1", "sku_name": "蓝", "price": "12", "stock": "5", "locked": "0", "sold": "1", "available": "5"},
    ]
    mock_r.pipeline.side_effect = [pipe_smembers, pipe_hgetall]

    with patch.object(stock_cache, "get_redis", return_value=mock_r):
        snap = stock_cache.snapshot(["P1"])
        assert snap["P1"]["S1"]["available"] == 9
        assert snap["P1"]["S2"]["available"] == 5
        assert not mock_r.scan_iter.called


def test_release_expired_uses_zset_and_syncs_mysql():
    mock_r = MagicMock()
    mock_r.zrangebyscore.side_effect = [["A_OLD", "A_STALE"], []]
    pipe = MagicMock()
    pipe.execute.return_value = [
        {"S1": "2", "__expires": "100"},
        {},  # 已被结算的残留 ZSET 项
    ]
    mock_r.pipeline.return_value = pipe
    mock_r.eval.return_value = 1

    with patch.object(stock_cache, "get_redis", return_value=mock_r), \
         patch.object(async_orders, "sync_expired_releases") as mock_sync:
        released_count = stock_cache.release_expired()
        assert released_count == 1
        assert not mock_r.scan_iter.called
        mock_r.zrem.assert_called_once_with(stock_cache.RESV_EXP_KEY, "A_STALE")
        mock_sync.assert_called_once_with({"A_OLD": {"S1": "2"}})
