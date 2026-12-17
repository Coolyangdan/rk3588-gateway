#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规则引擎（control 轮询与 MQTT 从机接入共用）。

values 统一为工程量：temperature=42.5 表示 42.5℃，pressure=101.3 表示 101.3kPa；
Modbus 与 MQTT 的协议差异由 modbus_map / mqtt_ingest 在入口处消化。
"""
from common import severity_int

SEVERITY_FALLBACK = 2


def compare(actual, op, limit):
    if op == ">":
        return actual > limit
    if op == "<":
        return actual < limit
    if op == ">=":
        return actual >= limit
    if op == "<=":
        return actual <= limit
    if op == "==":
        return abs(actual - limit) < 1e-9
    raise ValueError("不支持的比较符: %s" % op)


def rule_level(value, default=1):
    """规则 level 兼容旧写法（"L1"/"1"/1）；非法值回退 default，绝不抛异常。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value in (1, 2) else default
    text = str(value or "").strip().lower()
    if text in ("1", "l1"):
        return 1
    if text in ("2", "l2", "l3"):
        return 2
    return default


def rule_severity(rule, level):
    """显式 severity 优先；否则 level 2（停机）算高，level 1 算中。"""
    default = 3 if int(level) >= 2 else 2
    return severity_int(rule.get("severity"), default)


def evaluate_hits(values, ng_streak, rules=None):
    """返回 (level, notes, hits)；rules 为空时由调用方传当前配置。"""
    level = 0
    notes = []
    hits = []
    for r in rules or []:
        kind = r.get("type")
        if kind == "threshold":
            raw = values.get(r["register"])
            if raw is None:
                continue
            actual = float(raw)
            op = r.get("op", ">")
            limit = float(r["value"])
            if compare(actual, op, limit):
                lv = rule_level(r.get("level"), 1)
                level = max(level, lv)
                note = "%s(%.1f%s%.1f)" % (r["name"], actual, op, limit)
                notes.append(note)
                hits.append({"rule_name": r["name"], "level": lv,
                             "severity": rule_severity(r, lv),
                             "message": note, "value": round(actual, 2)})
        elif kind == "ng_consecutive":
            window = int(r.get("window", 3))
            if ng_streak >= window:
                lv = rule_level(r.get("level"), 2)
                level = max(level, lv)
                note = "%s(连续%d次NG)" % (r["name"], ng_streak)
                notes.append(note)
                hits.append({"rule_name": r["name"], "level": lv,
                             "severity": rule_severity(r, lv),
                             "message": note, "value": ng_streak})
    return level, notes, hits
