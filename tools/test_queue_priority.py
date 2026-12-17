#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""队列削峰与健康阈值测试。"""
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "project", "gateway")
sys.path.insert(0, GW)
sys.path.insert(0, os.path.join(GW, "webui"))

import common  # noqa: E402
import health_monitor as H  # noqa: E402
import services as S  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


def main():
    tmp = os.path.join(tempfile.gettempdir(), "gw-queue-" + os.urandom(4).hex())
    os.makedirs(tmp, exist_ok=True)
    cfg = {"storage": {"db_path": os.path.join(tmp, "queue.db"), "max_rows": 3,
                       "queue_warn_percent": 80}}
    q = common.EventQueue(cfg)
    q.enqueue("gateway/rk3588/detect", {"n": 1})
    q.enqueue("gateway/rk3588/telemetry", {"n": 2})
    q.enqueue("gateway/rk3588/telemetry", {"n": 3})
    q.enqueue("gateway/rk3588/detect", {"n": 4})
    q.enqueue("gateway/rk3588/telemetry", {"n": 5})
    rows = q.fetch(20)
    topics = [r["topic"] for r in rows]
    check("prune.rows", len(rows) == 3, topics)
    check("prune.keep.detect", topics.count("gateway/rk3588/detect") == 2, topics)
    check("prune.drop.oldest.telemetry", "n=2" not in [r["payload"] for r in rows],
          [r["payload"] for r in rows])
    st = q.stats()
    check("stats.rows", st["rows"] == 3, st)
    check("stats.percent", st["percent"] == 100.0, st)
    check("stats.dropped", st["dropped"] == 2, st)

    # 只有 detect 超限时才删 detect
    q.ack([r["id"] for r in rows])
    for i in range(4):
        q.enqueue("gateway/rk3588/detect", {"d": i})
    rows = q.fetch(20)
    check("detect.only.kept.max", len(rows) == 3, len(rows))
    check("detect.only.oldest.dropped", rows[0]["payload"] == '{"d": 1}',
          [r["payload"] for r in rows])
    q.close()

    # queue_stats 暴露上限/比例/等级
    old_cfg = S.load_config
    S.load_config = lambda: cfg
    try:
        qs = S.queue_stats(cfg["storage"]["db_path"])
    finally:
        S.load_config = old_cfg
    check("queue_stats.max", qs["max_rows"] == 3, qs)
    check("queue_stats.percent", qs["percent"] == 100.0, qs)
    check("queue_stats.level", qs["level"] == "critical", qs)

    # 健康阈值：显式 rows 为空时用百分比
    hcfg = {"storage": {"max_rows": 100, "queue_warn_percent": 80},
            "health": {}}
    checks = H.evaluate(hcfg, {}, {}, True, 85)
    queue = [c for c in checks if c["key"] == "queue"]
    check("health.queue.warn", len(queue) == 1 and "阈值 80" in queue[0]["message"],
          queue)
    checks = H.evaluate(hcfg, {}, {}, True, 79)
    check("health.queue.ok", not [c for c in checks if c["key"] == "queue"], checks)

    hcfg2 = {"storage": {"max_rows": 100, "queue_warn_percent": 80},
             "health": {"queue_warn_rows": 50}}
    checks = H.evaluate(hcfg2, {}, {}, True, 60)
    queue = [c for c in checks if c["key"] == "queue"]
    check("health.queue.explicit", len(queue) == 1 and "阈值 50" in queue[0]["message"],
          queue)

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    shutil.rmtree(tmp, ignore_errors=True)
    if FAIL:
        return 1
    print("OK queue_priority passed=%d" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
