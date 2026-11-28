"""数据库连接配置。所有 db_* 模块共用，避免到处复制粘贴密码。

口令等敏感项统一放在 config.json 的 database / mongo 段（该文件已被 .gitignore 排除），
也可以用环境变量覆盖：KB_DB_HOST / KB_DB_PORT / KB_DB_USER / KB_DB_PASSWORD / KB_MONGO_URI。
首次配置请运行：.venv/bin/python 工具/初始化配置.py

聊天记录的 NoSQL 存储（MongoDB）。容器由「一键启动全部.command」负责拉起：
    docker run -d --name testmall-mongo -p 127.0.0.1:27017:27017 \
      -v testmall_mongo_data:/data/db --restart unless-stopped mongo:7
"""
import pymysql

from 公共.app_config import db_config as _db_config, mongo_config as _mongo_config

# 保持模块级常量的老用法（其它模块大量 import 这两个名字）
DB_CONFIG = _db_config()
MONGO_CONFIG = _mongo_config()


def _read_db_config():
    """从库配置。未配置 database.read.host 时回退到主库（读写不分离）。"""
    from .app_config import get
    host = str(get("database.read.host", "") or "").strip()
    if not host:
        return DB_CONFIG
    return {
        "host": host,
        "port": int(get("database.read.port", 3306) or 3306),
        "user": str(get("database.read.user", DB_CONFIG["user"]) or DB_CONFIG["user"]),
        "password": str(get("database.read.password", DB_CONFIG["password"])
                        or DB_CONFIG["password"]),
        "database": DB_CONFIG["database"],
        "charset": DB_CONFIG["charset"],
    }


READ_CONFIG = _read_db_config()
_READ_ENABLED = READ_CONFIG is not DB_CONFIG
_READ_FAIL_WARNED = False


def get_conn():
    """获取主库连接（查询结果以 dict 返回）。写操作与强一致读一律用此函数。"""
    return pymysql.connect(**DB_CONFIG, cursorclass=pymysql.cursors.DictCursor)


def get_read_conn():
    """获取读连接：配置了从库则走从库，否则回退主库。

    用于可容忍短暂延迟的读密集查询（列表、统计、画像）。

    从库通常是另一台随时可能关机的机器，所以连接失败时**自动落回主库**，
    只告警一次 —— 查询变慢，但不会因为从库掉线而报错。
    """
    global _READ_FAIL_WARNED
    if _READ_ENABLED:
        try:
            return pymysql.connect(**READ_CONFIG, cursorclass=pymysql.cursors.DictCursor)
        except (pymysql.err.OperationalError, pymysql.err.InterfaceError) as exc:
            if not _READ_FAIL_WARNED:
                print(f"[db] 从库不可用，已自动改用主库：{exc}", flush=True)
                _READ_FAIL_WARNED = True
    return pymysql.connect(**DB_CONFIG, cursorclass=pymysql.cursors.DictCursor)


def read_enabled():
    """是否启用了读写分离。"""
    return _READ_ENABLED
