#!/usr/bin/env python3
"""P0 C10: docs endpoint counts are current (76) and no stale counts remain."""
from pathlib import Path

root = Path(__file__).resolve().parent.parent
docs = root / "docs"
main = (docs / "05-技术栈与项目说明.md").read_text(encoding="utf-8")
assert "76 个端点" in main, "docs/05 未写 76 个端点"
bad = ("56 个端点", "53 个端点", "API 56 条", "API 53 条", "API 49 条", "71 个端点",
       "75 个端点", "75 条 API")
hits = []
for path in sorted(docs.glob("*.md")):
    for line in path.read_text(encoding="utf-8").splitlines():
        if "| 2026-" in line:  # 变更记录保留历史计数
            continue
        for token in bad:
            if token in line:
                hits.append("%s: %s" % (path.name, token))
assert not hits, "残留旧计数: " + ", ".join(hits)
print("DOCS_76_OK")
