#!/bin/bash
# 生成/刷新压测包：导出顾客令牌 → 写 config.json → 打印发给伙伴的链接
# 用法：  bash 准备.sh https://xxxx.trycloudflare.com
#
# 商品目录和顾客账号在容器里（MySQL 只在内网），所以能进容器就进容器跑，
# 宿主机跑只会看到空目录、生成不出压测包。生成完再把文件同步到容器内，
# 这样 Flask 的 /load 路由能直接读到。
set -u

FOLDER="$(cd "$(dirname "$0")" && pwd)"
BASE="${1:-}"
ROOT="$(cd "$FOLDER/.." && pwd)"
CONTAINER="${LOAD_CONTAINER:-testmall-app-1}"
USERS="${LOAD_USERS:-10000}"
SEED_PASSWORD="${LOAD_PASSWORD:-12345}"

if [ -z "$BASE" ]; then
  echo "用法：bash 准备.sh https://你的公网地址"
  exit 1
fi
BASE="${BASE%/}"

EXPORT_ARGS=(
  export
  --users "$USERS"
  --base "$BASE"
  --target-orders 100000
  --target-window 1
)

mkdir -p "$FOLDER"

IN_DOCKER=0
if command -v docker >/dev/null 2>&1 && \
   docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$CONTAINER"; then
  IN_DOCKER=1
fi

if [ "$IN_DOCKER" = "1" ]; then
  echo "  在容器 $CONTAINER 内导出（宿主机看不到容器里的商品目录）"
  # 容器根文件系统是只读的，只有 /data 可写（挂的就是宿主机 商户界面/）
  docker cp "$ROOT/工具/秒杀压测.py" "$CONTAINER:/data/.poc_export.py" >/dev/null 2>&1
  docker exec -w /app -e PYTHONPATH=/app "$CONTAINER" python /data/.poc_export.py seed \
    --count "$USERS" --password "$SEED_PASSWORD"
  docker exec -w /app -e PYTHONPATH=/app "$CONTAINER" python /data/.poc_export.py "${EXPORT_ARGS[@]}" \
    --out "/data/压测包/tokens.json" --web "/data/压测包"
  RET=$?
  docker exec "$CONTAINER" rm -f /data/.poc_export.py >/dev/null 2>&1
  if [ $RET -eq 0 ]; then
    mkdir -p "$FOLDER"
    docker cp "$CONTAINER:/data/压测包/." "$FOLDER/" >/dev/null 2>&1
    docker exec "$CONTAINER" rm -rf /data/压测包 >/dev/null 2>&1
  fi
else
  echo "  在宿主机导出（若报「没有在售商品」，请先启动容器）"
  PY="$ROOT/.venv/bin/python"
  [ -x "$PY" ] || PY="$(command -v python3)"
  if [ -z "$PY" ]; then
    echo "✗ 找不到 python3"
    exit 1
  fi
  "$PY" "$ROOT/工具/秒杀压测.py" seed --count "$USERS" --password "$SEED_PASSWORD"
  "$PY" "$ROOT/工具/秒杀压测.py" "${EXPORT_ARGS[@]}" \
    --out "$FOLDER/tokens.json" --web "$FOLDER"
  RET=$?
fi

if [ "$RET" -ne 0 ]; then
  echo "✗ 生成失败（见上面的报错）"
  exit $RET
fi

LINK=$(head -n 1 "$FOLDER/压测链接.txt" 2>/dev/null | tr -d '[:space:]')
echo ""
echo "发给伙伴的链接："
echo "  $LINK"
echo ""
echo "文件都在：$FOLDER"
