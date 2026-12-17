#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MySQL 数据层: 连接配置、线程本地连接、查询/事务/健康检查。

设计要点:
- 只依赖 PyMySQL（板端 apt 的 python3-pymysql），缺包或配置关闭时
  整个对象进入 disabled 状态，调用方据此降级，不让采集链路崩。
- 口令不进 config.yaml: 放在 /etc/gateway/mysql.env（0600），
  由 db-init.sh 生成，服务启动时读入内存。
- 每个线程一条连接（control 的写线程、Web 的请求线程互不干扰），
  连接断了自动重连。
"""
import contextlib
import os
import sys
import threading

try:
    from common import load_config, DB_ENV_FILE
except ImportError:  # 直接以脚本方式运行/单测 import
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from common import load_config, DB_ENV_FILE

try:
    import pymysql
    import pymysql.cursors
except ImportError:  # 宿主开发机可能没装，静态测试不依赖它
    pymysql = None

DEFAULT_DB_CONFIG = {
    "enabled": True,
    "host": "127.0.0.1",
    "port": 3306,
    "name": "gateway",
    "user": "gateway",
    "password": "",
    "password_file": DB_ENV_FILE,
    "connect_timeout": 3,
    "history_retention_days": 30,
    "alerts_retention_days": 365,
    "api_calls_retention_days": 30,
    "audit_retention_days": 365,
}


def read_env_file(path):
    """解析 KEY=VALUE 形式的 env 文件；不存在返回 {}。"""
    env = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                env[key.strip()] = val.strip().strip('"').strip("'")
    except (IOError, OSError):
        return {}
    return env


def load_db_config(cfg=None):
    """把 config.yaml 的 database 段 + mysql.env 合成连接参数。"""
    cfg = cfg if cfg is not None else load_config()
    raw = (cfg or {}).get("database") or {}
    conf = dict(DEFAULT_DB_CONFIG)
    for key, val in raw.items():
        if key in conf and val is not None:
            conf[key] = val
    conf["enabled"] = bool(raw.get("enabled", False)) if raw else False
    conf["port"] = int(conf.get("port", 3306))
    conf["connect_timeout"] = int(conf.get("connect_timeout", 3))

    if not conf.get("password"):
        env = read_env_file(conf.get("password_file") or DB_ENV_FILE)
        conf["password"] = env.get("GATEWAY_DB_PASSWORD", "")
    return conf


class Database:
    """线程安全的 MySQL 访问对象（线程本地连接）。"""

    def __init__(self, conf=None):
        self.conf = conf or load_db_config()
        self._local = threading.local()
        self._lock = threading.Lock()
        self.last_error = ""

    @property
    def enabled(self):
        return bool(self.conf.get("enabled")) and pymysql is not None

    def unavailable_reason(self):
        if not self.conf.get("enabled"):
            return "database.enabled=false"
        if pymysql is None:
            return "缺少 PyMySQL（apt install python3-pymysql）"
        if not self.conf.get("password"):
            return "缺少数据库口令文件 %s" % self.conf.get("password_file")
        return ""

    def connect(self):
        if not self.enabled:
            raise RuntimeError(self.unavailable_reason() or "database disabled")
        return pymysql.connect(
            host=self.conf["host"],
            port=self.conf["port"],
            user=self.conf["user"],
            password=self.conf["password"],
            database=self.conf["name"],
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=False,
            connect_timeout=self.conf["connect_timeout"],
        )

    def connection(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self.connect()
            self._local.conn = conn
        else:
            try:
                conn.ping(reconnect=True)
            except Exception:
                self.close()
                conn = self.connect()
                self._local.conn = conn
        return conn

    def query(self, sql, args=None):
        with self.connection().cursor() as cur:
            cur.execute(sql, args or ())
            return cur.fetchall()

    def query_one(self, sql, args=None):
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def execute(self, sql, args=None):
        conn = self.connection()
        with conn.cursor() as cur:
            cur.execute(sql, args or ())
            rowcount = cur.rowcount
        conn.commit()
        return rowcount

    def execute_many(self, sql, seq):
        conn = self.connection()
        with conn.cursor() as cur:
            cur.executemany(sql, seq)
            rowcount = cur.rowcount
        conn.commit()
        return rowcount

    @contextlib.contextmanager
    def transaction(self):
        conn = self.connection()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def healthy(self, deep=False):
        """返回 (ok, detail)。deep=True 时额外查 mysql 版本与库大小。"""
        if not self.enabled:
            return False, self.unavailable_reason()
        try:
            row = self.query_one("SELECT VERSION() AS v, DATABASE() AS db")
            if not deep:
                return True, row["v"]
            size = self.query_one(
                "SELECT ROUND(SUM(data_length+index_length)/1024/1024, 1) AS mb "
                "FROM information_schema.tables WHERE table_schema=DATABASE()")
            return True, "MySQL %s / %s / %.1fMB" % (row["v"], row["db"], size["mb"] or 0)
        except Exception as exc:
            self.last_error = str(exc)
            try:
                self.close()
            except Exception:
                pass
            return False, str(exc)

    def table_counts(self):
        out = {}
        for row in self.query("SHOW TABLES"):
            # DictCursor 返回 {"Tables_in_gateway": "users"}，普通 cursor 返回元组
            if isinstance(row, dict):
                name = list(row.values())[0]
            else:
                name = row[0]
            cnt = self.query_one("SELECT COUNT(*) AS n FROM `%s`" % name)
            out[name] = int(cnt["n"])
        return out

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        self._local.conn = None


_singleton = None
_singleton_lock = threading.Lock()


def get_database(cfg=None):
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = Database(load_db_config(cfg))
        return _singleton
