#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""静态检查: project/gateway/schema.sql 的 8 张表、引擎、字符集、关键列与索引。

不需要 MySQL，纯文本解析，CI/宿主机都能跑:
    python tools/test_db_schema.py
成功输出: OK tables=8
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "project" / "gateway" / "schema.sql"

TABLES = {
    "schema_migrations", "users", "sessions", "api_catalog",
    "audit_logs", "api_calls", "slave_history", "alerts",
}


def table_blocks(sql):
    """把 schema.sql 按 CREATE TABLE 切成 {表名: 语句块}。"""
    blocks = {}
    for m in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\)\s*ENGINE=",
                         sql, re.S | re.I):
        blocks[m.group(1)] = m.group(2)
    return blocks


def main():
    sql = SCHEMA.read_text(encoding="utf-8")
    blocks = table_blocks(sql)

    assert set(blocks) == TABLES, "表集合不符: %s" % sorted(set(blocks) ^ TABLES)
    assert len(re.findall(r"\)\s*ENGINE=InnoDB", sql)) == len(TABLES), "每张表都必须是 InnoDB"
    assert sql.count("utf8mb4_0900_ai_ci") >= len(TABLES), "每张表都必须显式 utf8mb4_0900_ai_ci"

    def col(t, name):
        return re.search(r"^\s*%s\s+([A-Za-z]+(?:\([^)]*\))?)" % re.escape(name),
                         blocks[t], re.M | re.I)

    # users
    assert col("users", "username"), "users.username 缺失"
    assert "UNIQUE KEY uk_users_username" in blocks["users"], "username 必须唯一"
    assert re.search(r"role\s+ENUM\('admin','engineer','viewer'\)", blocks["users"]), \
        "role 必须是 admin/engineer/viewer"
    for c in ("password_hash", "must_change_password", "failed_attempts",
              "locked_until", "last_login_at"):
        assert col("users", c), "users.%s 缺失" % c

    # sessions
    assert re.search(r"sid\s+CHAR\(43\)", blocks["sessions"]), "sessions.sid 缺失"
    assert "FOREIGN KEY (user_id)" in blocks["sessions"], "sessions 必须外键到 users"
    assert "ON DELETE CASCADE" in blocks["sessions"], "sessions 级联删除"
    assert col("sessions", "csrf_token") and col("sessions", "expires_at")

    # api_catalog
    assert "UNIQUE KEY uk_api_catalog_route (method, path)" in blocks["api_catalog"]
    assert "UNIQUE KEY uk_api_catalog_name (name)" in blocks["api_catalog"]

    # audit_logs / api_calls
    for c in ("request_id", "username", "action", "result", "detail"):
        assert col("audit_logs", c), "audit_logs.%s 缺失" % c
    assert "ENUM('ok','denied','error')" in blocks["audit_logs"]
    for c in ("request_id", "api_name", "status", "duration_ms", "error_code"):
        assert col("api_calls", c), "api_calls.%s 缺失" % c

    # 采集历史 / 报警
    for c in ("slave_id", "temperature", "pressure", "level", "raw"):
        assert col("slave_history", c), "slave_history.%s 缺失" % c
    for c in ("slave_id", "rule_name", "level", "message", "acknowledged_at"):
        assert col("alerts", c), "alerts.%s 缺失" % c

    # 版本行
    assert re.search(r"INSERT INTO schema_migrations.*VALUES \(1,", sql, re.S), \
        "schema_migrations 缺少 version=1 行"

    print("OK tables=%d" % len(TABLES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
