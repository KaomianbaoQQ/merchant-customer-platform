# 商城后端镜像：代码进镜像，数据进卷（见 docker-compose.prod.yml）
# 基础镜像与本地 .venv 同为 Python 3.14，保证依赖版本（requirements.txt 已锁死）一致
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai \
    MPLCONFIGDIR=/tmp/matplotlib \
    KB_DATA_DIR=/data

WORKDIR /app

# curl 供健康检查用；tzdata 让日志时间与本地一致
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 10001 appuser

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appuser . .
RUN mkdir -p /data && chown appuser:appuser /data

# 非 root 运行；容器内只监听 8000，对外发布由 compose 限定到 127.0.0.1
USER appuser
EXPOSE 8000

HEALTHCHECK --interval=20s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health >/dev/null || exit 1

# 1 个 worker + 多线程：见 wsgi.py 顶部的说明（内存态令牌与限流计数）
CMD ["gunicorn", "wsgi:app", \
     "--bind", "0.0.0.0:8000", \
     "--workers", "1", "--threads", "16", \
     "--timeout", "120", "--graceful-timeout", "20", \
     "--access-logfile", "-", "--error-logfile", "-"]
