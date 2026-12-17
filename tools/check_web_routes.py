#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验 webui 路由与 api_registry.API_ROUTES 一致。

用法: python tools/check_web_routes.py
输出: OK routes=76 web=77（board bootstrap GET+POST）；不一致时列出差异并退出 1。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "project", "gateway")
sys.path.insert(0, GW)

from api_registry import API_ROUTES  # noqa: E402
from webui import handlers  # noqa: E402


def main():
    registry = set((row["method"], row["path"]) for row in API_ROUTES)
    web = set((row["method"], row["path"]) for row in handlers.ROUTES)
    # docs/02 把 GET/POST /api/board/bootstrap 写成同一节，registry 只登记 GET
    allowed_extra = set()
    if ("GET", "/api/board/bootstrap") in registry:
        allowed_extra.add(("POST", "/api/board/bootstrap"))
    missing = sorted(registry - web)
    extra = sorted(web - registry - allowed_extra)
    duplicates = []
    seen = set()
    for row in handlers.ROUTES:
        key = (row["method"], row["path"])
        if key in seen:
            duplicates.append(key)
        seen.add(key)
    print("registry=%d web=%d" % (len(registry), len(web)))
    for method, path in missing:
        print("MISSING %s %s" % (method, path))
    for method, path in extra:
        print("EXTRA   %s %s" % (method, path))
    for method, path in duplicates:
        print("DUP     %s %s" % (method, path))
    if len(registry) != 76:
        print("FAIL registry 数量应为 76，实际 %d" % len(registry))
        return 1
    if missing or extra or duplicates:
        print("FAIL 路由不一致")
        return 1
    if len(web) != 77:
        print("FAIL web 路由应为 77（76 + POST bootstrap）")
        return 1
    print("OK routes=%d web=%d" % (len(registry), len(web)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
