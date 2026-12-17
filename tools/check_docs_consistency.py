#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""C12 文档一致性：docs/02 覆盖全部 API 路径，docs/01 有 15 个配置路由，docs/03 写全部署步骤。

用法: python tools/check_docs_consistency.py
输出: C12_PASS routes=75 config_pages=15
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "project", "gateway")
sys.path.insert(0, GW)

from api_registry import API_ROUTES  # noqa: E402


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def main():
    docs = os.path.join(ROOT, "docs")
    d02 = read(os.path.join(docs, "02-API接口文档.md"))
    d01 = read(os.path.join(docs, "01-页面文档.md"))
    d03 = read(os.path.join(docs, "03-安装部署手册.md"))
    missing = [row["path"] for row in API_ROUTES if row["path"] not in d02]
    pages = sorted(set(re.findall(r"#/config/[a-z0-9-]+", d01)))
    need03 = ["gateway-web", "board_ui", "fonts-wqy-zenhei", "AutomaticLogin", "hmi-pin.json", "PIN"]
    missing03 = [item for item in need03 if item not in d03]
    if missing or len(pages) != 15 or missing03:
        print("C12_FAIL routes_missing=%d config_pages=%d docs03_missing=%s" %
              (len(missing), len(pages), ",".join(missing03) or "-"))
        for path in missing[:5]:
            print("  missing", path)
        return 1
    print("C12_PASS routes=%d config_pages=%d" % (len(API_ROUTES), len(pages)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
