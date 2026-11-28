#!/usr/bin/env bash
# 定时备份的入口（供 cron 调用）。
#
# 为什么单独一个文件、而且安装时会拷到 ~/Library/Application Support/testmall/：
#   macOS 的隐私保护（TCC）默认不允许 cron 读取外置卷 /Volumes。
#   如果 cron 直接执行外置盘上的脚本，连脚本本身都读不了，会静默失败。
#   所以把这份 runner 放到用户目录，日志也写到 ~/Library/Logs/，
#   权限不够时能留下一条能看懂的原因，而不是无声无息。
set -uo pipefail

PROJECT_DIR="${KB_PROJECT_DIR:-/Volumes/烤面包的硬盘/merchant-customer-platform}"
LOG="$HOME/Library/Logs/testmall-backup.log"

mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
# 日志超过 5MB 就截断，避免无限增长
if [ -f "$LOG" ] && [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 5242880 ]; then
  tail -n 500 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi
exec >> "$LOG" 2>&1

echo "=== $(date '+%F %T') 开始定时备份 ==="

if [ ! -d "$PROJECT_DIR" ]; then
  echo "项目目录不存在：${PROJECT_DIR}（外置盘没挂载？）"
  exit 2
fi
if ! ls "$PROJECT_DIR/备份" >/dev/null 2>&1; then
  cat <<'HINT'
无法读取项目目录（macOS 隐私保护拦截）。
一次性修复：系统设置 → 隐私与安全性 → 完全磁盘访问权限 → 点「+」
  按 Cmd+Shift+G 输入 /usr/sbin/cron → 添加并打开开关。
之后不需要再改任何东西。
HINT
  exit 3
fi

cd "$PROJECT_DIR" || exit 2
./工具/备份.sh backup
code=$?
echo "=== $(date '+%F %T') 结束，退出码 $code ==="
exit $code
