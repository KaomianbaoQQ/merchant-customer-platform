#!/usr/bin/env python3
"""配置 A(主) → B(从) 的 MySQL 主从复制。

在 A 上执行本脚本，自动完成：
1. 检查 A 是否开启 binlog / server-id；
2. 创建复制账号 repl；
3. 打印需要在 B 上执行的 CHANGE MASTER 语句与 B 的 my.cnf 配置。

由于 B 当前离线，脚本以「生成配置 + 打印指令」为主，不 attempts 连接 B。
B 上线后按其打印的指令在 B 的 MySQL 执行即可。

用法：
    python 工具/配置主从复制.py            # 生成配置与指令
    python 工具/配置主从复制.py --apply-a   # 在 A 上实际开启复制账号
"""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys_path = str(ROOT)
import sys
if sys_path not in sys.path:
    sys.path.insert(0, sys_path)

from 公共.db_config import get_conn

A_IP = "100.120.133.27"
B_IP = "100.101.145.17"
REPL_USER = "repl"
REPL_PASS_ENV = "KB_REPL_PASSWORD"


def _load_cfg():
    return json.loads((ROOT / "config.json").read_text(encoding="utf-8"))


def check_a():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW VARIABLES LIKE 'log_bin'")
            log_bin = cur.fetchone()
            cur.execute("SHOW VARIABLES LIKE 'server_id'")
            server_id = cur.fetchone()
            # MySQL 8.4+ / 9.x 把 SHOW MASTER STATUS 改名为 SHOW BINARY LOG STATUS
            try:
                cur.execute("SHOW BINARY LOG STATUS")
                master = cur.fetchone()
            except Exception:
                try:
                    cur.execute("SHOW MASTER STATUS")
                    master = cur.fetchone()
                except Exception:
                    master = None
        print("=== A 主库状态 ===")
        print(f"  log_bin  = {log_bin['Value'] if log_bin else '?'}")
        print(f"  server_id= {server_id['Value'] if server_id else '?'}")
        print(f"  master   = {master}")
        return log_bin, server_id, master
    finally:
        conn.close()


def apply_a(password):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE USER IF NOT EXISTS '{REPL_USER}'@'{B_IP}' IDENTIFIED BY %s",
                (password,),
            )
            cur.execute(
                f"GRANT REPLICATION SLAVE ON *.* TO '{REPL_USER}'@'{B_IP}'"
            )
            cur.execute("FLUSH PRIVILEGES")
        conn.commit()
        print(f"复制账号 {REPL_USER}@{B_IP} 已就绪")
    except Exception as e:
        conn.rollback()
        print(f"创建复制账号失败：{e}")
    finally:
        conn.close()


def print_b_instructions(password):
    print("\n=== B 从库需要执行的操作 ===")
    print("1) B 的 my.cnf 增加（Windows 通常在 C:\\ProgramData\\MySQL\\...\\my.ini）：")
    print(f"   [mysqld]\n   server-id=2\n   log_bin=mysql-bin\n   replicate-do-db=cs\n")
    print("   改完重启 MySQL。")
    print("\n2) 从 A 导出全量数据（在 A 上执行）：")
    cfg = _load_cfg()
    db = cfg.get("database", {})
    print(f"   mysqldump -h127.0.0.1 -u{db.get('user','root')} -p "
          f"--single-transaction --master-data=2 cs > cs_dump.sql")
    print("   把 cs_dump.sql 传给 B 并导入：")
    print("   mysql -uroot -p cs < cs_dump.sql")
    print("\n3) 在 B 的 MySQL 执行（CHANGE MASTER）：")
    print(f"   CHANGE MASTER TO")
    print(f"     MASTER_HOST='{A_IP}',")
    print(f"     MASTER_PORT=3306,")
    print(f"     MASTER_USER='{REPL_USER}',")
    print(f"     MASTER_PASSWORD='{password}',")
    print(f"     MASTER_AUTO_POSITION=0;")
    print("   START SLAVE;")
    print("   SHOW SLAVE STATUS\\G")
    print("\n4) 确认 Slave_IO_Running=Yes 且 Slave_SQL_Running=Yes。")


def print_app_config():
    print("\n=== A 业务进程启用读写分离 ===")
    print("在启动 API / Worker 前设置环境变量（指向 B 的从库）：")
    print(f"   export KB_DB_READ_HOST={B_IP}")
    print("   export KB_DB_READ_PORT=3306")
    print("   export KB_DB_READ_USER=<从库只读账号>")
    print("   export KB_DB_READ_PASSWORD=<口令>")
    print("不设置则自动回退主库，行为与改造前一致。")


def main():
    p = argparse.ArgumentParser(description="配置 A→B MySQL 主从复制")
    p.add_argument("--apply-a", action="store_true", help="在 A 上实际创建复制账号")
    p.add_argument("--repl-password", default="", help="复制账号口令")
    args = p.parse_args()

    password = args.repl_password or __import__("os").environ.get(REPL_PASS_ENV, "")
    check_a()
    if args.apply_a:
        if not password:
            print(f"错误：请用 --repl-password 或 {REPL_PASS_ENV} 提供复制口令")
            return
        apply_a(password)
    print_b_instructions(password or "<口令>")
    print_app_config()


if __name__ == "__main__":
    main()
