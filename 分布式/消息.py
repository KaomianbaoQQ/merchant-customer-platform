"""消息队列封装：默认 Redis Streams，Kafka 作为可选后端。

为什么默认不用 Kafka：库存预占、抢占锁、订单状态、节点心跳本来就都放在 Redis 里，
把队列也放进同一个 Redis，任意计算节点只需要连 A 的 6379 一个端口，
少一个 9092、少一套 Kafka 容器，也少一个可能挂掉的依赖。

切换后端：
    KB_DIST_BACKEND=redis   （默认）Redis Streams，消费组语义与 Kafka 对齐
    KB_DIST_BACKEND=kafka   沿用 Kafka（需要 KB_DIST_KAFKA_BROKERS）

对上层暴露的接口保持 KafkaConsumer 的形状（poll / commit / close），
Worker 不需要关心底层是哪一种。
"""
import json
import threading
import time

from .配置 import settings

_PRODUCER = None
_FLUSH_THREAD = None
_LOCK = threading.Lock()

# 单个 stream 的大致上限；订单落库后消息只用于追溯，超出部分按近似长度裁剪
STREAM_MAXLEN = 200000
# 超过这个时间还没被 ack 的消息，由其他节点接管（节点崩溃/重启时兜底）
CLAIM_IDLE_MS = 60000


def backend():
    """当前后端名：redis / kafka。"""
    return str(settings().get("backend") or "redis").strip().lower()


# --------------------------------------------------------------------------
# Redis Streams
# --------------------------------------------------------------------------

class _Record:
    """与 Kafka 的 ConsumerRecord 对齐，只暴露 Worker 用到的字段。"""

    __slots__ = ("value", "offset")

    def __init__(self, value, offset):
        self.value = value
        self.offset = offset


class _RedisConsumer:
    """把 Redis Streams 消费组包装成 KafkaConsumer 的 poll/commit 形状。"""

    def __init__(self, name):
        from .库存 import get_redis

        cfg = settings()
        self._r = get_redis()
        self._stream = cfg["topic"]
        self._group = cfg["consumer_group"]
        self._name = name or "worker"
        self._ack = []
        self._warned_claim = False
        self._ensure_group()

    def _ensure_group(self):
        """创建消费组。id=0 表示连历史消息一起投递，避免 Worker 起晚丢单。"""
        try:
            self._r.xgroup_create(self._stream, self._group, id="0", mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" in str(exc):
                return
            from .状态 import RedisUnavailable
            raise RedisUnavailable(f"无法创建消费组：{exc}") from exc

    def _decode(self, msg_id, fields):
        raw = (fields or {}).get("data")
        if raw is None:
            return None
        try:
            return _Record(json.loads(raw), msg_id)
        except Exception:
            return None

    def _reclaim(self, max_records):
        """接管长时间未确认的消息（原节点崩溃/被 kill 时）。

        Redis 6.2+ 用 XAUTOCLAIM；老版本不支持就跳过，不影响正常消费。
        """
        try:
            result = self._r.xautoclaim(
                self._stream, self._group, self._name,
                min_idle_time=CLAIM_IDLE_MS, start_id="0-0", count=max_records,
            )
        except Exception as exc:
            if not self._warned_claim:
                print(f"[消息] 跳过未确认消息接管（{exc}）", flush=True)
                self._warned_claim = True
            return []
        if not isinstance(result, (list, tuple)) or len(result) < 2:
            return []
        out = []
        for item in result[1] or []:
            if not item or len(item) < 2:
                continue
            # 解析不出来的（毒消息）也记录 id，处理完直接确认，避免永久积压
            self._ack.append(item[0])
            rec = self._decode(item[0], item[1])
            if rec is not None:
                out.append(rec)
        return out

    def poll(self, timeout_ms=1000, max_records=200):
        """返回 {stream: [record]}；没有消息时返回空 dict。"""
        max_records = max(1, int(max_records))
        claimed = self._reclaim(min(max_records, 64))
        if claimed:
            return {self._stream: claimed}

        try:
            resp = self._r.xreadgroup(
                self._group, self._name, {self._stream: ">"},
                count=max_records, block=int(timeout_ms),
            )
        except Exception as exc:
            # 统一成 RedisUnavailable：Worker 会以退出码 75 重启，且不确认消息
            from .状态 import RedisUnavailable
            raise RedisUnavailable(f"读取队列失败：{exc}") from exc
        if not resp:
            return {}

        batches = {}
        for stream, items in resp:
            records = []
            for msg_id, fields in items or []:
                self._ack.append(msg_id)
                rec = self._decode(msg_id, fields)
                if rec is not None:
                    records.append(rec)
            if records:
                batches[stream] = records
        return batches

    def defer(self, msg_id):
        """把这条消息留在 pending 里，先不确认。

        场景：原节点被关机/杀掉，抢占锁（poc:claim，TTL 300 秒）还没过期，
        接管的节点抢不到锁。此时若照常 ack，这条请求就静默消失了——订单不会
        落库，前端也查不到。留在 pending 里，60 秒后会再次被接管，锁过期后
        就能正常处理，代价只是这一单晚几分钟。
        """
        if not msg_id:
            return
        try:
            self._ack.remove(msg_id)
        except ValueError:
            pass

    def commit(self):
        """确认已处理的消息。Redis 不可达时抛异常，宁可重投也不静默丢单。"""
        ids = self._ack
        self._ack = []
        if not ids:
            return
        try:
            self._r.xack(self._stream, self._group, *ids)
        except Exception as exc:
            from .状态 import RedisUnavailable
            raise RedisUnavailable(f"消息确认失败：{exc}") from exc

    def close(self):
        pass


def _redis_consumer(name=None):
    return _RedisConsumer(name)


# --------------------------------------------------------------------------
# Kafka（可选后端）
# --------------------------------------------------------------------------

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


def _kafka_consumer():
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


# --------------------------------------------------------------------------
# 对外统一接口
# --------------------------------------------------------------------------

def enqueue(payload):
    """投递一条异步订单消息。返回 (是否成功, 提示)。"""
    cfg = settings()
    try:
        if backend() == "kafka":
            p = producer()
            key = str(payload.get("request_id") or "").encode("utf-8")
            p.send(cfg["topic"], key=key, value=payload)
            # kafka-python 的 producer 没有 poll()；后台 flush 线程负责批次投递。
            return True, ""

        from .库存 import get_redis
        body = json.dumps(payload, ensure_ascii=False)
        get_redis().xadd(cfg["topic"], {"data": body},
                         maxlen=STREAM_MAXLEN, approximate=True)
        return True, ""
    except Exception as exc:
        return False, f"消息队列投递失败：{exc}"


def consumer(name=None):
    """创建一个消费者（每个 Worker 进程各自持有）。

    name 在 Redis Streams 下是消费者名，重投/接管时用于区分节点。
    """
    if backend() == "kafka":
        return _kafka_consumer()
    return _redis_consumer(name)


def flush(timeout=5):
    """显式 flush（压测结束或关闭接口时调用），仅 Kafka 后端有意义。"""
    if _PRODUCER is not None:
        return _PRODUCER.flush(timeout=timeout)
    return None
