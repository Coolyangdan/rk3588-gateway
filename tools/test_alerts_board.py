#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单测: 板端批量确认/清除报警端点（不依赖 MySQL）。

覆盖 POST /api/board/alerts/ack 与 /api/board/alerts/delete 的 ids 校验、
SQL 形状、rowcount 语义、DB 不可用与审计。
用法: python tools/test_alerts_board.py
成功输出: OK alerts_board checks=10 failed=0
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GW = ROOT / "project" / "gateway"
sys.path.insert(0, str(GW))
os.environ.setdefault("GATEWAY_CONFIG", str(GW / "config.yaml"))

from webui import handlers  # noqa: E402


class FakeDB(object):
    def __init__(self, rowcount=2, enabled=True):
        self.enabled = enabled
        self.rowcount = rowcount
        self.calls = []

    def query_one(self, sql, args=None):
        return None

    def execute(self, sql, args=None):
        self.calls.append((" ".join(sql.split()), args))
        return self.rowcount


class FakeCtx(object):
    def __init__(self, db, body):
        self._db = db
        self.db = db
        self.body = body
        self.user_id = None
        self.username = None
        self.ip = "127.0.0.1"
        self.request_id = "req-test"
        self.config_path = str(GW / "config.yaml")

    def database(self):
        return self._db


CHECKS = []


def check(name, cond, detail=""):
    CHECKS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (("  " + str(detail)) if detail else ""))


def expect_error(fn, body, code, status, db=None):
    db = db or FakeDB()
    try:
        fn(FakeCtx(db, body))
    except handlers.ApiError as exc:
        return exc.code == code and exc.status == status
    return False


def audit_detail(db, action):
    for sql, args in db.calls:
        if not sql.startswith("INSERT INTO audit_logs"):
            continue
        args = args or ()
        try:
            detail = json.loads(args[7] or "{}")
        except (TypeError, ValueError, IndexError):
            detail = {}
        if len(args) >= 8 and args[4] == action:
            return detail
    return None


def main():
    db = FakeDB(rowcount=2)
    result = handlers.board_alerts_ack(FakeCtx(db, {"ids": [3, "1", 3, 2]}))
    check("ack.result", result == {"requested": 3, "acked": 2}, result)
    update_calls = [c for c in db.calls if c[0].startswith("UPDATE alerts")]
    check("ack.sql", bool(update_calls) and update_calls[0][1] == ("board", 3, 1, 2)
          and "acknowledged_by=%s" in update_calls[0][0]
          and "AND acknowledged_at IS NULL" in update_calls[0][0], update_calls[:1])

    db2 = FakeDB(rowcount=0)
    result2 = handlers.board_alerts_ack(FakeCtx(db2, {"ids": [999999999]}))
    check("ack.stale", result2 == {"requested": 1, "acked": 0}, result2)

    db3 = FakeDB(rowcount=1)
    result3 = handlers.board_alerts_delete(FakeCtx(db3, {"ids": [7, 8]}))
    check("delete.result", result3 == {"requested": 2, "deleted": 1}, result3)
    delete_calls = [c for c in db3.calls if c[0].startswith("DELETE FROM alerts")]
    check("delete.sql", bool(delete_calls)
          and delete_calls[0][0] == "DELETE FROM alerts WHERE id IN (%s,%s)"
          and delete_calls[0][1] == (7, 8), delete_calls[:1])

    check("ack.empty", expect_error(handlers.board_alerts_ack, {"ids": []},
                                    "VALIDATION_FAILED", 400))
    check("ack.bad.values", all(expect_error(handlers.board_alerts_ack, {"ids": [v]},
                                             "VALIDATION_FAILED", 400)
                                for v in (True, 0, -1, "abc", 3.5)))
    check("ack.too.many", expect_error(handlers.board_alerts_ack, {"ids": list(range(1, 202))},
                                       "VALIDATION_FAILED", 400))
    check("ack.db.down", expect_error(handlers.board_alerts_ack, {"ids": [1]},
                                      "DB_UNAVAILABLE", 503, FakeDB(enabled=False)))

    ack_audit = audit_detail(db, "board.alerts.ack") or {}
    del_audit = audit_detail(db3, "board.alerts.delete") or {}
    check("audit.written",
          ack_audit.get("requested") == 3 and ack_audit.get("acked") == 2
          and del_audit.get("requested") == 2 and del_audit.get("deleted") == 1,
          (ack_audit, del_audit))

    failed = len([1 for _, ok in CHECKS if not ok])
    print("OK alerts_board checks=%d failed=%d" % (len(CHECKS), failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
