#!/bin/sh
# 构建 B 节点计算 Worker 镜像。
# 项目目录在 exFAT 外置卷上，Docker 读取时会遇到 ._ AppleDouble 文件导致
# xattr 错误，因此先把最小文件集复制到本地临时目录再构建。
set -e

SRC="$(cd "$(dirname "$0")/.." && pwd)"
BUILD="$(mktemp -d /tmp/kb-worker-build.XXXXXX)"
trap 'rm -rf "$BUILD"' EXIT

mkdir -p "$BUILD/分布式" "$BUILD/公共" "$BUILD/售后" "$BUILD/物流" "$BUILD/商户界面"

for f in Dockerfile.worker entrypoint.sh 配置.py 库存.py 状态.py 消息.py Worker.py; do
  cp "$SRC/分布式/$f" "$BUILD/分布式/$f"
done
# 镜像只含 Worker 依赖链，去掉目录模块以避免循环导入与缺失文件
cat > "$BUILD/分布式/__init__.py" <<'PYEOF'
"""分布式订单 Worker 运行包（精简版）。"""
from . import 库存, 状态, 消息

__all__ = ["库存", "状态", "消息"]
PYEOF
# store / platform_state / chat_store 是下单校验商品目录的依赖，缺了会报「商品服务不可用」
for f in __init__.py app_config.py db_config.py inventory.py store.py platform_state.py chat_store.py; do
  cp "$SRC/公共/$f" "$BUILD/公共/$f"
done
for f in __init__.py order.py; do
  cp "$SRC/售后/$f" "$BUILD/售后/$f"
done
for f in __init__.py repository.py status.py waybill.py; do
  cp "$SRC/物流/$f" "$BUILD/物流/$f"
done
cp "$SRC/config.example.json" "$BUILD/config.example.json"

# 商品目录是下单校验要用到的只读快照；缺失时给空文件，别让 docker build 因 COPY 失败
if [ -f "$SRC/商户界面/products.json" ]; then
  cp "$SRC/商户界面/products.json" "$BUILD/商户界面/products.json"
else
  printf '[]\n' > "$BUILD/商户界面/products.json"
fi
if [ -f "$SRC/商户界面/platform_state.json" ]; then
  cp "$SRC/商户界面/platform_state.json" "$BUILD/商户界面/platform_state.json"
else
  printf '{}\n' > "$BUILD/商户界面/platform_state.json"
fi

IMAGE="${KB_WORKER_IMAGE:-kb-order-worker:latest}"
echo "[build] 上下文=$BUILD 镜像=$IMAGE"
docker build -f "$BUILD/分布式/Dockerfile.worker" -t "$IMAGE" "$BUILD"
echo "[build] 完成：$IMAGE"
