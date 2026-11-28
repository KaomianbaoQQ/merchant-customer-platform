#!/usr/bin/env bash
# 构建 app 镜像：先把代码「干净地」拷到本地 APFS 临时目录再构建。
#
# 为什么不能直接 docker build .：
#   项目在外置 exFAT 盘上，macOS 会不断生成 ._* 附属文件（隧道脚本每次写 公网地址.txt
#   都会再生一个），BuildKit 读上下文时会报
#   failed to xattr ._xxx: operation not permitted 并直接失败。
#   拷到 /tmp 之后没有 AppleDouble，构建稳定；也顺便把 .venv/备份/结果 排除在外。
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STAGE="${KB_BUILD_STAGE:-/tmp/testmall-build}"
TAG="${APP_TAG:-latest}"

command -v rsync >/dev/null || { echo "需要 rsync"; exit 1; }

rm -rf "$STAGE"
mkdir -p "$STAGE"
rsync -a \
  --exclude '.git' --exclude '.venv' --exclude '__pycache__' \
  --exclude '._*' --exclude '.DS_Store' \
  --exclude '备份' --exclude '结果' --exclude 'backups' \
  --exclude '*.zip' --exclude '*.tar' --exclude '*.tar.gz' \
  --exclude '商户界面/images' \
  --exclude 'config.json' --exclude '.env' --exclude '集群状态.json' \
  --exclude '售后/admin.json' \
  "$PROJECT_DIR"/ "$STAGE"/

echo "构建上下文：$STAGE"
docker build -t "testmall-app:$TAG" "$STAGE"

echo "完成：testmall-app:$TAG"
echo "下一步：docker compose -f docker-compose.prod.yml up -d --no-deps --no-build app"
