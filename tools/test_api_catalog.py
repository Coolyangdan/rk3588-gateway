#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""静态检查: api_registry.py 与 docs/02 的 76 条路由一致。

不依赖 MySQL、不依赖 pymysql，可在任意机器上跑:
    python tools/test_api_catalog.py
成功输出: OK routes=76 catalog=76
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "project" / "gateway"))

import api_registry  # noqa: E402


def main():
    doc = (ROOT / "docs" / "02-API接口文档.md").read_text(encoding="utf-8")
    doc_routes = set(re.findall(r"^#### (GET|POST|PUT|DELETE|PATCH) (\S+)\s*$", doc, re.M))

    reg = [(r["method"], r["path"]) for r in api_registry.API_ROUTES]
    names = [r["name"] for r in api_registry.API_ROUTES]

    assert len(reg) == len(set(reg)), "api_registry 有重复 method+path"
    assert len(names) == len(set(names)), "api_registry 有重复 name"
    assert len(reg) == 76, "api_registry 应为 76 条，实际 %d" % len(reg)
    assert len(doc_routes) == 76, "docs/02 应为 76 条，实际 %d" % len(doc_routes)

    missing = sorted(set(reg) - doc_routes)
    extra = sorted(doc_routes - set(reg))
    assert not missing, "api_registry 有、docs/02 没有: %s" % missing
    assert not extra, "docs/02 有、api_registry 没有: %s" % extra

    print("OK routes=%d catalog=%d" % (len(doc_routes), len(reg)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
