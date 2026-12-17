#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单测: POST /api/alerts/delete 的 ids 校验、删除行数与审计（不依赖 MySQL）。

用法: python tools/test_alerts_delete.py
成功输出: OK alerts_delete checks=8 failed=0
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

    def execute(self, sql, args=None):
        self.calls.append((" ".join(sql.split()), args))
        return self.rowcount


class FakeCtx(object):
    def __init__(self, db, body):
        self._db = db
        self.db = db
        self.body = body
        self.user_id = 1
        self.username = "admin"
        self.ip = "127.0.0.1"
        self.request_id = "req-test"
        self.config_path = str(GW / "config.yaml")

    def database(self):
        return self._db


CHECKS = []


def check(name, cond, detail=""):
    CHECKS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (("  " + str(detail)) if detail else ""))


def expect_error(body, code, status, db=None):
    db = db or FakeDB()
    try:
        handlers.alerts_delete(FakeCtx(db, body))
    except handlers.ApiError as exc:
        return exc.code == code and exc.status == status
    return False


def main():
    db = FakeDB(rowcount=2)
    result = handlers.alerts_delete(FakeCtx(db, {"ids": [3, "1", 3, 2]}))
    check("valid.result", result == {"requested": 3, "deleted": 2}, result)
    delete_calls = [c for c in db.calls if c[0].startswith("DELETE FROM alerts")]
    check("valid.sql", bool(delete_calls) and
          delete_calls[0][0] == "DELETE FROM alerts WHERE id IN (%s,%s,%s)" and
          delete_calls[0][1] == (3, 1, 2), delete_calls[:1])

    db2 = FakeDB(rowcount=0)
    result2 = handlers.alerts_delete(FakeCtx(db2, {"ids": [999999999]}))
    check("stale.id", result2 == {"requested": 1, "deleted": 0}, result2)

    check("empty.ids", expect_error({"ids": []}, "VALIDATION_FAILED", 400))
    check("not.list", expect_error({"ids": "3"}, "VALIDATION_FAILED", 400))
    check("bad.values", all(expect_error({"ids": [v]}, "VALIDATION_FAILED", 400)
                            for v in (True, 0, -1, "abc", 3.5)))
    check("too.many", expect_error({"ids": list(range(1, 1002))}, "VALIDATION_FAILED", 400))
    check("db.down", expect_error({"ids": [1]}, "DB_UNAVAILABLE", 503,
                                  FakeDB(enabled=False)))

    audit = [c for c in db.calls if c[0].startswith("INSERT INTO audit_logs")]
    ok_audit = False
    if audit:
        args = audit[-1][1] or ()
        try:
            detail = json.loads(args[7] or "{}")
        except (TypeError, ValueError, IndexError):
            detail = {}
        ok_audit = len(args) >= 8 and args[4] == "alerts.delete" and \
            detail.get("requested") == 3 and detail.get("deleted") == 2
    check("audit.written", ok_audit, audit[-1] if audit else "no audit call")

    failed = len([1 for _, ok in CHECKS if not ok])
    print("OK alerts_delete checks=%d failed=%d" % (len(CHECKS), failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
