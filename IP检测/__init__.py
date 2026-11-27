"""IP 检测模块：在线 IP 查询 + 风险判定。

对外提供：
    query_ip()   查询 IP 归属地
    evaluate()   判定请求 IP 风险，返回 Decision(action, reasons)
    record_login_failure()  记录登录失败事件（由准入钩子在响应后调用）
"""
from .查询 import query_ip
from .风控 import Decision, evaluate, record_login_failure

__all__ = ["query_ip", "Decision", "evaluate", "record_login_failure"]
