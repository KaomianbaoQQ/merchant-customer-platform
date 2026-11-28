"""容器 / WSGI 入口。

本地开发仍然用 `python main.py`（Flask 自带服务器）；容器里由 gunicorn 加载本文件：

    gunicorn wsgi:app --workers 1 --threads 16

为什么固定 1 个 worker：平台管理员令牌、登录限流计数、令牌吊销名单都在进程内存里，
多进程会各算各的（A 进程登录、B 进程不认）。线程数足够覆盖 I/O 等待。
要横向扩容，先把这三样挪到 Redis，再调 --workers。
"""
import time

from 公共 import inventory
from 后端.app import bootstrap, create_app


def _bootstrap_with_retry(attempts=30, delay=2.0):
    """等数据库就绪再建表：容器编排里 mysql 可能比 app 晚几秒可用。"""
    last = None
    for i in range(attempts):
        try:
            bootstrap()
            print("[wsgi] 建表 / 自检完成", flush=True)
            return
        except Exception as exc:                       # noqa: BLE001 启动期故意兜住
            last = exc
            print(f"[wsgi] 初始化失败（第 {i + 1}/{attempts} 次）：{exc}", flush=True)
            time.sleep(delay)
    raise SystemExit(f"[wsgi] 数据库未就绪，启动中止：{last}")


_bootstrap_with_retry()
# 过期未支付的库存预占需要定时释放
inventory.start_cleanup_worker()
app = create_app()
