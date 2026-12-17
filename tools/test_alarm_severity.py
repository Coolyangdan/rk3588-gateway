#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""告警三级 severity 单测（宿主可跑）。

覆盖: common 映射、规则 level→severity 推导、evaluate_hits 输出、
Web 规则校验、alerts SQL/DBWriter 落库字段。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway"))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway", "webui"))
os.environ.setdefault("GATEWAY_CONFIG", os.path.join(ROOT, "project", "gateway", "config.yaml"))
os.environ.setdefault("GATEWAY_DB_PATH", os.path.join(ROOT, "project", "gateway", "dist", "test-severity.db"))

import common as C
import control_service as CS
from webui import handlers as H

checks = []


def check(name, cond, detail=""):
    checks.append((name, bool(cond), detail))


# ---- 1. common 映射 ----
for raw, want in (("low", 1), ("medium", 2), ("high", 3), ("1", 1), ("2", 2),
                  ("3", 3), ("l1", 1), ("l2", 2), ("l3", 3), (1, 1), (3, 3)):
    check("severity_int %r" % (raw,), C.severity_int(raw, 0) == want, C.severity_int(raw, 0))
check("severity_int invalid->default", C.severity_int("urgent", 2) == 2)
check("severity_int bool->default", C.severity_int(True, 2) == 2)
check("severity_name", [C.severity_name(v) for v in (1, 2, 3)] == ["low", "medium", "high"])
check("SEVERITY_LABELS", [C.SEVERITY_LABELS[v] for v in (1, 2, 3)] == ["低", "中", "高"])

# ---- 2. 规则 level→severity 推导 ----
check("rule severity explicit", CS._rule_severity({"severity": "high"}, 1) == 3)
check("rule severity default L1->中", CS._rule_severity({}, 1) == 2)
check("rule severity default L2->高", CS._rule_severity({}, 2) == 3)
check("rule severity bad falls back", CS._rule_severity({"severity": "urgent"}, 1) == 2)

# ---- 3. evaluate_hits 输出带 severity ----
CS.RULES = [
    {"name": "高温", "type": "threshold", "register": "temperature",
     "op": ">", "value": 60, "level": 1, "severity": "medium"},
    {"name": "高温停机", "type": "threshold", "register": "temperature",
     "op": ">", "value": 80, "level": 2},
    {"name": "连续NG", "type": "ng_consecutive", "window": 3, "level": "L1",
     "severity": "low"},
]
level, notes, hits = CS.evaluate_hits({"temperature": 850}, 5)
by_name = {h["rule_name"]: h for h in hits}
check("evaluate_hits 命中 3 条", len(hits) == 3, [h["rule_name"] for h in hits])
check("evaluate level 取最大", level == 2, level)
check("显式 medium 落 2", by_name.get("高温", {}).get("severity") == 2)
check("L2 默认落高 3", by_name.get("高温停机", {}).get("severity") == 3)
check("显式 low 落 1", by_name.get("连续NG", {}).get("severity") == 1)
check("hit 含 message/value", all("message" in h and "value" in h for h in hits))

CS.RULES = [{"name": "坏规则", "type": "threshold", "register": "pressure",
             "op": ">", "value": 1, "level": "L1", "severity": "urgent"}]
level2, _, hits2 = CS.evaluate_hits({"pressure": 20}, 0)
check("坏 severity 不拖垮循环", len(hits2) == 1 and hits2[0]["severity"] == 2, hits2)

# ---- 4. Web 规则校验 ----
clean, errors = H._validate_rules([
    {"name": "高温", "type": "threshold", "register": "temperature",
     "op": ">", "value": 60, "level": "L1", "severity": "high"}])
check("_validate_rules severity=high", not errors and clean[0]["severity"] == "high",
      (errors, clean))
clean, errors = H._validate_rules([
    {"name": "高温", "type": "threshold", "register": "temperature",
     "op": ">", "value": 60, "level": "L1", "severity": "urgent"}])
check("_validate_rules 拒绝非法 severity",
      not clean and errors and errors[0]["field"].endswith("severity"), errors)
clean, errors = H._validate_rules([
    {"name": "高温", "type": "threshold", "register": "temperature",
     "op": ">", "value": 60, "level": "L2"}])
check("_validate_rules 缺省 L2→high", not errors and clean[0]["severity"] == "high",
      (errors, clean))

# ---- 5. 落库/查询字段 ----
src = open(os.path.join(ROOT, "project", "gateway", "dbwriter.py"), encoding="utf-8").read()
check("dbwriter INSERT 含 severity", "INSERT INTO alerts" in src and "severity" in src)
src = open(os.path.join(ROOT, "project", "gateway", "webui", "handlers.py"), encoding="utf-8").read()
check("handlers alerts SELECT 含 severity", "a.severity" in src or "severity, message" in src)
check("handlers 支持 severity 过滤", "severity_int(sev_raw" in src)
check("handlers 返回 severity_name", "severity_name(item.get" in src)

failed = sum(1 for _, ok, _ in checks if not ok)
for name, ok, detail in checks:
    print(("PASS " if ok else "FAIL ") + name + (("  " + str(detail)) if detail and not ok else ""))
if failed:
    print("FAILED alarm_severity failed=%d" % failed)
    return_code = 1
else:
    print("OK alarm_severity checks=%d failed=0" % len(checks))
    return_code = 0
sys.exit(return_code)
