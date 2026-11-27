"""Kafka 生产 / 消费封装。

生产端进程内复用一个 KafkaProducer，并由后台线程定期 flush，避免每条消息
都同步等待 broker；消费端关闭自动提交，由 Worker 在整批处理完成后提交位点。
"""
import json
import threading
import time

from .配置 import settings

_PRODUCER = None
_FLUSH_THREAD = None
_LOCK = threading.Lock()


def producer():
    """获取（或创建）进程内共享的 KafkaProducer。"""
    global _PRODUCER, _FLUSH_THREAD
    if _PRODUCER is None:
        with _LOCK:
            if _PRODUCER is None:
                from kafka import KafkaProducer
                cfg = settings()
                _PRODUCER = KafkaProducer(
                    bootstrap_servers=cfg["kafka_brokers"],
                    value_serializer=lambda v: json.dumps(v, ensure_ascii=False).encode("utf-8"),
                    linger_ms=5,
                    batch_size=64 * 1024,
                    compression_type="gzip",
                    acks=1,
                    retries=3,
                )
                interval = max(1, int(cfg["producer_flush_seconds"]))

                def flusher():
                    while True:
                        time.sleep(interval)
                        try:
                            _PRODUCER.flush(timeout=1)
                        except Exception:
                            pass

                _FLUSH_THREAD = threading.Thread(target=flusher, name="poc-kafka-flush", daemon=True)
                _FLUSH_THREAD.start()
    return _PRODUCER


def enqueue(payload):
    """投递一条异步订单消息。返回 (是否成功, 提示)。"""
    cfg = settings()
    try:
        p = producer()
        key = str(payload.get("request_id") or "").encode("utf-8")
        p.send(cfg["topic"], key=key, value=payload)
        # kafka-python 的 producer 没有 poll()；后台 flush 线程负责批次投递。
        return True, ""
    except Exception as exc:
        return False, f"消息队列投递失败：{exc}"


def consumer():
    """创建一个 KafkaConsumer（每个 Worker 进程各自持有）。"""
    from kafka import KafkaConsumer
    cfg = settings()
    return KafkaConsumer(
        cfg["topic"],
        bootstrap_servers=cfg["kafka_brokers"],
        group_id=cfg["consumer_group"],
        auto_offset_reset=cfg["auto_offset_reset"],
        enable_auto_commit=False,
        max_poll_records=int(cfg["batch_size"]),
        value_deserializer=lambda b: json.loads(b.decode("utf-8")),
    )


def flush(timeout=5):
    """显式 flush（压测结束或关闭接口时调用）。"""
    if _PRODUCER is not None:
        return _PRODUCER.flush(timeout=timeout)
    return None
