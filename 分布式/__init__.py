"""分布式订单 POC：Redis 原子库存 + Kafka 削峰 + 多 Worker 落库。

对外导出：
    from 分布式 import 库存, 状态, 消息, 目录, 配置
"""
from . import 库存, 状态, 消息, 目录

__all__ = ["库存", "状态", "消息", "目录"]
