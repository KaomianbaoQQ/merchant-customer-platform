#!/bin/sh
# 容器内备份：在 mysql:8.0 镜像里执行（该镜像自带 mysqldump / tar / gzip）。
#
# 为什么不在宿主机用 cron：macOS 的隐私保护默认禁止 cron 读外置卷，
# 而 Docker 守护进程本身有权限（bind mount 由它来读），所以把调度放进容器可以绕开。
#
# 挂载约定（见 docker-compose.prod.yml 的 backup 服务）：
#   /src      项目根目录（只读）
#   /backup   宿主机 ./备份
# 产物与宿主机版 备份.sh 完全一致：<时间戳>/mysql_cs.sql.gz + data.tar.gz + MANIFEST.txt
set -eu

TS="$(date +%Y%m%d_%H%M%S)"
OUT="/backup/$TS"
DB="${MYSQL_DATABASE:-cs}"
LOG="/backup/备份.log"
KEEP_DAYS="${KB_BACKUP_KEEP:-7}"

# 日志超过 5MB 截断
if [ -f "$LOG" ] && [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 5242880 ]; then
  tail -n 500 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi
exec >> "$LOG" 2>&1

echo "=== $(date '+%F %T') 开始容器内备份 $TS ==="

mkdir -p "$OUT"

# 1) 数据库
if ! MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -h mysql -uroot \
      --single-transaction --quick --routines --events \
      --default-character-set=utf8mb4 --databases "$DB" > "$OUT/mysql_$DB.sql"; then
  echo "MySQL 导出失败，本次备份作废"
  rm -rf "$OUT"
  exit 1
fi
gzip -9 "$OUT/mysql_$DB.sql"
[ -s "$OUT/mysql_$DB.sql.gz" ] || { echo "导出结果为空，作废"; rm -rf "$OUT"; exit 1; }

# 2) 商户数据（商品 / 余额 / 图片 / 知识库映射）+ 管理员账号
TARGETS="商户界面"
[ -f /src/售后/admin.json ] && TARGETS="商户界面 售后/admin.json"
# shellcheck disable=SC2086
if ! tar -czf "$OUT/data.tar.gz" -C /src $TARGETS; then
  echo "数据打包失败，本次备份作废"
  rm -rf "$OUT"
  exit 1
fi

# 3) 清单 + 权限
{
  echo "time=$TS"
  echo "db=$DB"
  echo "source=container"
  ls -l "$OUT"
} > "$OUT/MANIFEST.txt"
chmod -R go-rwx "$OUT" 2>/dev/null || true

TABLES="$(gzip -dc "$OUT/mysql_$DB.sql.gz" | grep -c '^CREATE TABLE' || true)"
FILES="$(tar -tzf "$OUT/data.tar.gz" | wc -l | tr -d ' ')"
echo "完成：$OUT ｜ 建表语句 $TABLES 条 ｜ 数据文件 $FILES 个"

# 4) 只保留最近 N 天
find /backup -mindepth 1 -maxdepth 1 -type d -name '20*_*' -mtime "+$KEEP_DAYS" 2>/dev/null \
  | while IFS= read -r old; do
      echo "清理过期备份：$(basename "$old")"
      rm -rf "$old"
    done

echo "=== $(date '+%F %T') 结束 ==="
