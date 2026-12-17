#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""审计日志哈希链: 追加时把上一条 entry_hash 写进下一条，篡改/删除可被发现。

链只覆盖新写入的行；升级前的旧行 entry_hash 为 NULL，verify 会以 legacy 计数
跳过，不把历史数据误报为篡改。
"""
import hashlib
import json

FIELDS = ("request_id", "user_id", "username", "ip", "action",
          "target", "result", "detail")


def _value(row, key):
    value = (row or {}).get(key)
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def detail_value(value):
    """把 detail 规范成紧凑 JSON；兼容 MySQL JSON 列读回的 dict/list。"""
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                      sort_keys=True)


def canonical(row):
    """稳定序列化参与哈希的字段；detail 统一走规范 JSON。"""
    return json.dumps([detail_value((row or {}).get("detail"))
                       if k == "detail" else _value(row, k)
                       for k in FIELDS],
                      ensure_ascii=False, separators=(",", ":"))


def entry_hash(row, prev_hash):
    body = (prev_hash or "") + canonical(row)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def verify_rows(rows):
    """按 id 升序校验。返回 {ok, checked, legacy, broken_at, reason}。"""
    prev = ""
    checked = 0
    legacy = 0
    for row in sorted(rows or [], key=lambda r: int(r.get("id") or 0)):
        stored = row.get("entry_hash") or ""
        if not stored:
            legacy += 1
            continue
        if (row.get("prev_hash") or "") != prev:
            return {"ok": False, "checked": checked, "legacy": legacy,
                    "broken_at": row.get("id"), "reason": "prev-hash-mismatch"}
        expected = entry_hash(row, prev)
        if expected != stored:
            return {"ok": False, "checked": checked, "legacy": legacy,
                    "broken_at": row.get("id"), "reason": "entry-hash-mismatch"}
        prev = stored
        checked += 1
    return {"ok": True, "checked": checked, "legacy": legacy,
            "broken_at": None, "reason": ""}


def append(db, fields):
    """读取链尾、计算哈希并插入；返回 (prev_hash, entry_hash)。"""
    row = dict(fields)
    if row.get("detail") is not None:
        row["detail"] = detail_value(row["detail"])
    row["result"] = row.get("result") or "ok"
    tail = db.query_one(
        "SELECT entry_hash FROM audit_logs "
        "WHERE entry_hash IS NOT NULL ORDER BY id DESC LIMIT 1")
    prev = (tail or {}).get("entry_hash") or ""
    row["prev_hash"] = prev
    row["entry_hash"] = entry_hash(row, prev)
    db.execute(
        "INSERT INTO audit_logs (request_id, user_id, username, ip, action, target, "
        "result, detail, prev_hash, entry_hash) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (row.get("request_id"), row.get("user_id"), row.get("username"),
         row.get("ip"), row.get("action"), row.get("target"),
         row.get("result") or "ok", row.get("detail"),
         row["prev_hash"], row["entry_hash"]))
    return row["prev_hash"], row["entry_hash"]


def verify_db(db):
    rows = db.query(
        "SELECT id, request_id, user_id, username, ip, action, target, result, "
        "detail, prev_hash, entry_hash FROM audit_logs ORDER BY id ASC")
    return verify_rows(rows)
