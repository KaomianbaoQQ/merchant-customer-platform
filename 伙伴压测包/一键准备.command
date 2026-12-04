#!/bin/bash
# 双击运行：重新生成压测包（会问你公网地址）
# 正常情况下不需要单独跑——「打开控制台.command」启动时会自动调用。
set -u
cd "$(dirname "$0")" || exit 1
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

DEFAULT=""
[ -f "./压测链接.txt" ] && DEFAULT=$(sed -E 's#(/load/.*)$##' "$(pwd)/压测链接.txt" 2>/dev/null)

echo "========== 生成伙伴压测包 =========="
echo ""
if [ -n "$DEFAULT" ]; then
  printf "公网地址 [%s]：" "$DEFAULT"
else
  printf "公网地址（形如 https://xxxx.trycloudflare.com）："
fi
read -r INPUT
BASE="${INPUT:-$DEFAULT}"
if [ -z "$BASE" ]; then
  echo "✗ 地址不能为空"
  printf "按回车键关闭窗口..."
  read -r _
  exit 1
fi

bash "./准备.sh" "$BASE"
echo ""
printf "按回车键关闭窗口..."
read -r _ || true
