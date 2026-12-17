#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""审计哈希链测试（不连 MySQL）。"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "project" / "gateway"))

import audit_chain as AC  # noqa: E402

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, detail)


class FakeDB:
    def __init__(self):
        self.rows = []

    def query_one(self, sql, args=None):
        rows = [r for r in self.rows if r.get("entry_hash")]
        return {"entry_hash": rows[-1]["entry_hash"]} if rows else None

    def query(self, sql, args=None):
        return self.rows

    def execute(self, sql, args=None):
        self.rows.append({
            "id": len(self.rows) + 1,
            "request_id": args[0], "user_id": args[1], "username": args[2],
            "ip": args[3], "action": args[4], "target": args[5],
            "result": args[6], "detail": args[7],
            "prev_hash": args[8], "entry_hash": args[9],
        })
        return 1


def main():
    check("canonical.stable", AC.canonical({"action": "a", "detail": {"x": 1}}) ==
          AC.canonical({"detail": {"x": 1}, "action": "a"}))
    check("hash.length", len(AC.entry_hash({"action": "a"}, "")) == 64)
    check("detail.dict-string-equal",
          AC.canonical({"action": "a", "detail": {"x": 1}}) ==
          AC.canonical({"action": "a", "detail": '{"x": 1}'}))

    db = FakeDB()
    AC.append(db, {"action": "login", "username": "admin", "detail": {"ok": True}})
    AC.append(db, {"action": "save", "username": "admin", "target": "security"})
    AC.append(db, {"action": "logout", "username": "admin"})
    out = AC.verify_rows(db.rows)
    check("chain.ok", out["ok"] and out["checked"] == 3 and out["legacy"] == 0, out)
    check("chain.prev", db.rows[1]["prev_hash"] == db.rows[0]["entry_hash"])
    check("chain.genesis", db.rows[0]["prev_hash"] == "")

    bad = [dict(r) for r in db.rows]
    bad[1]["target"] = "tampered"
    out2 = AC.verify_rows(bad)
    check("tamper.detect", not out2["ok"] and out2["broken_at"] == 2 and out2["reason"] == "entry-hash-mismatch", out2)

    missing = [r for r in db.rows if r["id"] != 1]
    out3 = AC.verify_rows(missing)
    check("delete.detect", not out3["ok"] and out3["broken_at"] == 2, out3)

    legacy = [{"id": 1, "action": "old", "entry_hash": None, "prev_hash": None}] + db.rows
    for i, row in enumerate(legacy):
        row = dict(row)
        row["id"] = i + 1
        legacy[i] = row
    out4 = AC.verify_rows(legacy)
    check("legacy.skip", out4["ok"] and out4["legacy"] == 1, out4)

    import json
    roundtrip = [dict(r) for r in db.rows]
    roundtrip[0]["detail"] = json.loads(roundtrip[0]["detail"])
    out5 = AC.verify_rows(roundtrip)
    check("json-column.roundtrip", out5["ok"] and out5["checked"] == 3, out5)

    print("AUDIT_CHAIN_RESULT %d %d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
