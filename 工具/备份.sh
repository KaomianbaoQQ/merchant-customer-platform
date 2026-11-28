#!/usr/bin/env bash
# 备份 / 恢复 / 校验：一套命令对应「数据被删了还能回来」
#
#   ./工具/备份.sh backup              备份一次（MySQL 逻辑备份 + 商户数据目录），保留最近 7 天
#   ./工具/备份.sh list                列出已有备份
#   ./工具/备份.sh verify [名字]       校验备份能解开、dump 里有建表语句（默认校验最新一份）
#   ./工具/备份.sh restore <名字>      恢复（会二次确认；恢复前先自动备份一次当前状态）
#
# 备份目录默认 备份/，可用 KB_BACKUP_DIR 覆盖；异地一份请自行复制到云盘 / 另一台机器。
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

COMPOSE_FILE="docker-compose.prod.yml"
ENV_FILE=".env"
BACKUP_DIR="${KB_BACKUP_DIR:-$PROJECT_DIR/备份}"
KEEP_DAYS="${KB_BACKUP_KEEP:-7}"

die() { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }
info() { printf '\033[36m%s\033[0m\n' "$*"; }
ok() { printf '\033[32m%s\033[0m\n' "$*"; }

[[ -f "$COMPOSE_FILE" ]] || die "找不到 $COMPOSE_FILE"
[[ -f "$ENV_FILE" ]] || die "找不到 ${ENV_FILE}（cp .env.docker.example .env 后填写）"

# 从 .env 读取库名（不把口令带到宿主机命令行）
DB_NAME="$(grep -E '^MYSQL_DATABASE=' "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '"' || true)"
DB_NAME="${DB_NAME:-cs}"

running() {
  docker compose -f "$COMPOSE_FILE" ps --status running --services 2>/dev/null | grep -qx "$1"
}

cmd_backup() {
  local ts dir
  ts="$(date +%Y%m%d_%H%M%S)"
  dir="$BACKUP_DIR/$ts"
  mkdir -p "$dir"

  running mysql || die "mysql 容器没在运行，先 docker compose -f $COMPOSE_FILE up -d"

  info "1/3 导出 MySQL（库 ${DB_NAME}）…"
  # 在容器内执行，口令不落到宿主机进程列表；
  # \$MYSQL_ROOT_PASSWORD 由容器内的 sh 展开，$DB_NAME 在宿主机展开
  docker compose -f "$COMPOSE_FILE" exec -T mysql sh -c \
    "exec mysqldump -uroot -p\"\$MYSQL_ROOT_PASSWORD\" --single-transaction --quick --routines --events --default-character-set=utf8mb4 --databases \"$DB_NAME\"" \
    | gzip -9 > "$dir/mysql_$DB_NAME.sql.gz"
  [[ -s "$dir/mysql_$DB_NAME.sql.gz" ]] || die "导出结果为空，备份失败"

  info "2/3 打包商户数据（商品 / 资金 / 图片 / 知识库映射）…"
  local extras=()
  [[ -f 售后/admin.json ]] && extras+=(售后/admin.json)   # 管理员账号，丢了就进不了后台
  tar -czf "$dir/data.tar.gz" -C "$PROJECT_DIR" 商户界面 "${extras[@]}"

  info "3/3 记录清单…"
  {
    echo "time=$ts"
    echo "db=$DB_NAME"
    echo "compose=$COMPOSE_FILE"
    echo "git=$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
    ls -l "$dir"
  } > "$dir/MANIFEST.txt"

  chmod -R go-rwx "$dir"
  cmd_verify "$ts" >/dev/null
  ok "备份完成：$dir"
  info "异地一份：把该目录拷到云盘或另一台机器，例如"
  echo "  rsync -av \"$dir\" /Volumes/备份盘/testmall/"
  prune
}

prune() {
  # 只删本脚本生成的「日期时间」目录，别误伤别的文件
  local old
  while IFS= read -r old; do
    [[ -n "$old" ]] || continue
    info "清理过期备份：$(basename "$old")"
    rm -rf "$old"
  done < <(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20*_*' -mtime "+$KEEP_DAYS" 2>/dev/null | sort)
}

latest() {
  find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20*_*' 2>/dev/null | sort | tail -1
}

cmd_list() {
  [[ -d "$BACKUP_DIR" ]] || { info "还没有备份（${BACKUP_DIR}）"; return 0; }
  local found=0 d
  while IFS= read -r d; do
    [[ -n "$d" ]] || continue
    found=1
    printf '%-16s %8s  %s\n' "$(basename "$d")" \
      "$(du -sh "$d" 2>/dev/null | cut -f1)" \
      "$( [[ -f "$d/MANIFEST.txt" ]] && wc -l < "$d/MANIFEST.txt" | tr -d ' ' || echo 0 ) 项清单"
  done < <(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20*_*' | sort)
  [[ "$found" = 1 ]] || info "还没有备份（${BACKUP_DIR}）"
}

cmd_verify() {
  local name="${1:-}" dir dump tables
  if [[ -n "$name" ]]; then dir="$BACKUP_DIR/$name"; else dir="$(latest)"; fi
  [[ -n "$dir" && -d "$dir" ]] || die "找不到备份目录：${dir:-（空）}"

  dump="$dir/mysql_$DB_NAME.sql.gz"
  [[ -f "$dump" ]] || die "备份里没有 $dump"
  gzip -t "$dump" || die "MySQL 备份包损坏（gzip -t 失败）"
  tables="$(gzip -dc "$dump" | grep -c '^CREATE TABLE' || true)"
  [[ "$tables" -gt 0 ]] || die "MySQL 备份里没有建表语句，可能是空库"

  [[ -f "$dir/data.tar.gz" ]] || die "备份里没有 data.tar.gz"
  tar -tzf "$dir/data.tar.gz" >/dev/null || die "data.tar.gz 损坏"
  local files
  files="$(tar -tzf "$dir/data.tar.gz" | wc -l | tr -d ' ')"

  ok "校验通过：$(basename "$dir") ｜ 建表语句 $tables 条 ｜ 数据文件 $files 个"
}

cmd_restore() {
  local name="${1:-}" dir
  [[ -n "$name" ]] || die "用法：$0 restore <备份目录名>（用 list 查看）"
  dir="$BACKUP_DIR/$name"
  [[ -d "$dir" ]] || die "找不到备份：$dir"
  cmd_verify "$name" >/dev/null || die "备份校验不通过，拒绝恢复"

  echo "即将用 ${name} 覆盖当前数据库（${DB_NAME}）与 商户界面/ 数据。"
  read -r -p "先自动备份当前状态，确认继续？输入 yes 继续：" ans
  [[ "$ans" == "yes" ]] || { info "已取消"; exit 0; }

  cmd_backup || die "恢复前自动备份失败，已中止（当前数据未改动）"

  running mysql || die "mysql 容器没在运行"

  info "恢复 MySQL …"
  gzip -dc "$dir/mysql_$DB_NAME.sql.gz" | \
    docker compose -f "$COMPOSE_FILE" exec -T mysql sh -c \
      'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD"'

  info "恢复商户数据 …"
  tar -xzf "$dir/data.tar.gz" -C "$PROJECT_DIR"

  info "重启 app 让缓存重新加载 …"
  docker compose -f "$COMPOSE_FILE" restart app >/dev/null
  ok "恢复完成：$name"
}

case "${1:-}" in
  backup)  cmd_backup ;;
  list)    cmd_list ;;
  verify)  cmd_verify "${2:-}" ;;
  restore) cmd_restore "${2:-}" ;;
  *) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//' ;;
esac
