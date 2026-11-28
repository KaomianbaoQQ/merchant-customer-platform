#!/usr/bin/env bash
# 安装「每天 03:30 自动备份」：可重复执行，不会重复写条目。
#
#   ./工具/安装定时备份.sh           安装 / 更新
#   ./工具/安装定时备份.sh remove    卸载
#   ./工具/安装定时备份.sh test      立刻用 runner 跑一次（验证逻辑）
#
# 说明：macOS 的 cron 默认无权读取外置卷，首次安装后需要一次性授权
# 系统设置 → 隐私与安全性 → 完全磁盘访问权限 → + → /usr/sbin/cron
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNNER_DIR="$HOME/Library/Application Support/testmall"
RUNNER="$RUNNER_DIR/backup-runner.sh"
LOG="$HOME/Library/Logs/testmall-backup.log"
MARK="# testmall-daily-backup"
CRON_LINE="30 3 * * * /bin/bash \"$RUNNER\""

write_crontab() {
  local tmp
  tmp="$(mktemp)"
  crontab -l 2>/dev/null | grep -v "testmall-daily-backup" | grep -v "backup-runner.sh" > "$tmp" || true
  printf 'SHELL=/bin/bash\nPATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin\n' >> "$tmp"
  [[ -n "${1:-}" ]] && printf '%s\n%s\n' "$MARK" "$CRON_LINE" >> "$tmp"
  crontab "$tmp"
  rm -f "$tmp"
}

case "${1:-install}" in
  remove)
    write_crontab ""
    echo "已移除定时备份条目（runner 与历史备份保留）"
    ;;
  test)
    echo "立即执行一次 runner（日志：${LOG}）"
    KB_PROJECT_DIR="$PROJECT_DIR" bash "$RUNNER"
    echo "退出码 $?"
    tail -n 12 "$LOG"
    ;;
  install)
    mkdir -p "$RUNNER_DIR"
    # runner 放到用户目录：cron 读不了外置卷上的脚本
    sed "s#^PROJECT_DIR=.*#PROJECT_DIR=\"$PROJECT_DIR\"#" \
      "$PROJECT_DIR/工具/备份定时.sh" > "$RUNNER"
    chmod +x "$RUNNER"
    write_crontab yes
    echo "已安装：每天 03:30 执行"
    echo "  runner: $RUNNER"
    echo "  日志:   $LOG"
    echo "  备份:   $PROJECT_DIR/备份/"
    echo
    if ls "$PROJECT_DIR/备份" >/dev/null 2>&1; then
      cat <<'HINT'
还剩一步（只需做一次）：给 cron 授予外置盘访问权限
  系统设置 → 隐私与安全性 → 完全磁盘访问权限 → 点「+」
  → Cmd+Shift+G 输入 /usr/sbin/cron → 添加并打开开关
HINT
    fi
    ;;
  *)
    sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
    ;;
esac
