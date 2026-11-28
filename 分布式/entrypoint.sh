#!/bin/sh
set -e

# 由环境变量生成最小 config.json：Worker 只需要 database 与 distributed 两段。
# 其它密钥一律不落在 B 节点。
cat > /app/config.json <<EOF
{
  "database": {
    "host": "${KB_DB_HOST:-127.0.0.1}",
    "port": ${KB_DB_PORT:-3306},
    "user": "${KB_DB_USER:-root}",
    "password": "${KB_DB_PASSWORD:-}",
    "name": "${KB_DB_NAME:-cs}",
    "charset": "utf8mb4"
  },
  "distributed": {
    "enabled": true,
    "redis_url": "${KB_DIST_REDIS_URL:-redis://127.0.0.1:6379/0}",
    "kafka_brokers": ["${KB_DIST_KAFKA_BROKERS:-127.0.0.1:9092}"],
    "topic": "${KB_DIST_TOPIC:-poc.orders}",
    "consumer_group": "${KB_DIST_CONSUMER_GROUP:-poc-order-workers}",
    "auto_offset_reset": "${KB_DIST_AUTO_OFFSET_RESET:-earliest}",
    "status_ttl": ${KB_DIST_STATUS_TTL:-3600},
    "reservation_ttl": ${KB_DIST_RESERVATION_TTL:-900},
    "catalog_ttl": ${KB_DIST_CATALOG_TTL:-30},
    "bypass_access_control": true,
    "batch_size": ${KB_DIST_BATCH_SIZE:-200},
    "poll_timeout_ms": ${KB_DIST_POLL_TIMEOUT_MS:-1000},
    "producer_flush_seconds": 1
  }
}
EOF

# 允许 docker run ... image <自定义命令> 覆盖默认启动，便于排查
if [ "$#" -gt 0 ]; then
  exec "$@"
fi

WORKERS="${KB_DIST_WORKERS:-4}"
NODE="${KB_DIST_NODE_NAME:-B}"

echo "[entrypoint] 节点=${NODE} Worker数=${WORKERS} MySQL=${KB_DB_HOST:-127.0.0.1}"
exec python -m 分布式.Worker --workers "$WORKERS" --node-name "$NODE"
