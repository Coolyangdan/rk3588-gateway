#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""health_monitor 纯函数单测（宿主可跑，不依赖 systemd/MySQL/板端）。"""
import json
import os
import sqlite3
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway"))
import health_monitor as H

checks = []


def check(name, cond, detail=""):
    checks.append((name, bool(cond), detail))


class FakeRun:
    def __init__(self, states):
        self.states = states
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)

        class P:
            stdout = self.states.get(cmd[-1], "unknown") + "\n"
        return P()


class FakeConnect:
    def __init__(self, ok):
        self.ok = ok

    def __call__(self, addr, timeout=None):
        if not self.ok:
            raise OSError("refused")

        class S:
            def close(self):
                pass
        return S()


def tmp_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


def main():
    # 1. 关键服务不在 -> 高；unknown 不误报
    units = {"gateway-web": "active", "gateway-control": "failed",
             "gateway-uplink": "unknown", "mysql": "active"}
    cfg = {"health": {"critical_units": list(units)}}
    out = H.evaluate(cfg, {}, units, True, 0, now=1000)
    check("unit.failed.high", [c for c in out if c["key"] == "unit:gateway-control"
                               and c["severity"] == 3])
    check("unit.unknown.skipped", not [c for c in out if "uplink" in c["key"]])

    # 2. MQTT 不可达 -> 高
    cfg2 = {"mqtt": {"host": "127.0.0.1", "port": 1883}, "health": {"critical_units": []}}
    out = H.evaluate(cfg2, {}, {}, False, 0, now=1000)
    check("mqtt.high", [(c["key"], c["severity"]) for c in out] == [("mqtt", 3)])

    # 3. 从机离线/超时/采集异常
    state = {"slaves": {
        "s1": {"name": "一号", "online": False},
        "s2": {"name": "二号", "online": True, "ts": "2026-12-11T09:00:00", "last_ts": "2026-12-11T09:00:00"},
        "s3": {"name": "三号", "online": True, "last_ts": "2026-12-11T09:59:00", "error": "CRC"},
    }}
    now = time.mktime(time.strptime("2026-12-11T10:20:00", "%Y-%m-%dT%H:%M:%S"))
    got = {c["key"]: c["severity"] for c in H.slave_checks(state, stale_seconds=90, now=now)}
    check("slave.offline.high", got.get("slave:s1:offline") == 3, got)
    check("slave.stale.medium", got.get("slave:s2:stale") == 2, got)
    check("slave.error.medium", got.get("slave:s3:error") == 2, got)

    # 4. 队列积压 -> 低；阈值可配
    cfg3 = {"health": {"critical_units": [], "queue_warn_rows": 10}}
    out = H.evaluate(cfg3, {}, {}, True, 10, now=1000)
    check("queue.low", [(c["key"], c["severity"]) for c in out] == [("queue", 1)])
    check("queue.below", not H.evaluate(cfg3, {}, {}, True, 9, now=1000))

    # 5. 状态转变去重：首次出现、等级变化、恢复各一条
    prev = {"queue": {"severity": 1, "message": "上传队列积压 10 条（阈值 10）"}}
    events, snap = H.diff_checks(prev, [{"key": "queue", "severity": 1, "message": "x"}])
    check("dedupe.same", events == [] and snap["queue"]["severity"] == 1, events)
    events, _ = H.diff_checks(prev, [{"key": "queue", "severity": 2, "message": "y"},
                                     {"key": "mqtt", "severity": 3, "message": "z"}])
    check("dedupe.new+change", len(events) == 2 and {e["key"] for e in events} == {"mqtt", "queue"}, events)
    events, _ = H.diff_checks(prev, [], report_recovery=True)
    check("dedupe.recovery", len(events) == 1 and events[0]["recovered"] and events[0]["severity"] == 1, events)
    events, _ = H.diff_checks(prev, [], report_recovery=False)
    check("dedupe.no_recovery", events == [])

    # 6. 命中写 MySQL 的 severity 字段
    class W:
        def __init__(self):
            self.rows = []

        def submit(self, kind, row):
            self.rows.append((kind, row))

    w = W()
    H.submit_alerts(w, [{"key": "mqtt", "severity": 3, "message": "MQTT 断"}])
    check("submit.severity", w.rows and w.rows[0][0] == "alert"
          and w.rows[0][1]["severity"] == 3 and "高" in w.rows[0][1]["message"], w.rows)

    # 7. 队列行数（只读打开临时 sqlite）
    tmpdir = tempfile.mkdtemp()
    dbp = os.path.join(tmpdir, "queue.db")
    conn = sqlite3.connect(dbp)
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT, topic TEXT, payload TEXT)")
    for _ in range(3):
        conn.execute("INSERT INTO events(ts,topic,payload) VALUES('t','x','{}')")
    conn.commit()
    conn.close()
    check("queue_rows.temp", H.queue_rows(dbp) == 3, H.queue_rows(dbp))
    check("queue_rows.missing", H.queue_rows(os.path.join(tmpdir, "nope.db")) == 0)

    # 8. run_once 端到端：写 state 文件、只发变化、恢复也发
    statedir = tempfile.mkdtemp()
    stpath = os.path.join(statedir, "health-state.json")
    writer = W()
    cfg4 = {"health": {"critical_units": ["gateway-web"], "queue_warn_rows": 999},
            "mqtt": {"host": "", "port": 1883}, "storage": {"db_path": dbp}}
    run = FakeRun({"gateway-web": "failed"})
    n1 = H.run_once(cfg4, writer, state_path=stpath, run=run, connect=FakeConnect(True), now=1000)
    n2 = H.run_once(cfg4, writer, state_path=stpath, run=run, connect=FakeConnect(True), now=1010)
    check("run_once.first_only", n1 == 1 and n2 == 0, (n1, n2))
    ok_run = FakeRun({"gateway-web": "active"})
    n3 = H.run_once(cfg4, writer, state_path=stpath, run=ok_run, connect=FakeConnect(True), now=1020)
    check("run_once.recovery", n3 == 1 and writer.rows[-1][1]["severity"] == 1, writer.rows[-1:])
    with open(stpath, encoding="utf-8") as f:
        saved = json.load(f)
    check("run_once.state", saved.get("checks") == {} and saved.get("ts"))

    # 9. systemctl 缺失 -> unknown，不误报
    def boom(cmd, **kw):
        raise FileNotFoundError("systemctl")
    check("unit.no_systemctl", H.unit_state("gateway-web", run=boom) == "unknown")
    check("unit.list", H.unit_state("gateway-web", run=FakeRun({"gateway-web": "active"})) == "active")

    # 10. 资源阈值：队列老化/磁盘/证书/备份
    cfg5 = {"health": {"queue_age_warn_seconds": 300, "disk_free_percent": 10,
                       "cert_warn_days": 30, "backup_warn_hours": 36}}
    res = H.resource_checks(cfg5, {"queue_oldest_age": 301, "disk_free_percent": 5.0,
                                   "certs": {"web": 10.0, "mqtt_server": 90.0},
                                   "backup_age_seconds": 40 * 3600})
    keys = [c["key"] for c in res]
    check("resources.all", keys == ["queue:age", "disk:free", "cert:web:expiry", "backup:age"], keys)
    check("resources.ok", H.resource_checks(cfg5, {"queue_oldest_age": 10,
          "disk_free_percent": 50.0, "certs": {"web": 90.0}, "backup_age_seconds": 60}) == [])
    cfg6 = {"health": {"critical_units": [], "queue_warn_rows": 999},
            "storage": {"db_path": "/nonexistent"}}
    out = H.evaluate(cfg6, {}, {}, True, 0, now=1000,
                     resources={"queue_oldest_age": 400, "disk_free_percent": None,
                                "certs": {}, "backup_age_seconds": None})
    check("resources.in_evaluate", [c["key"] for c in out] == ["queue:age"], out)

    failed = [c for c in checks if not c[1]]
    for name, ok, detail in checks:
        print("%-26s %s%s" % (name, "PASS" if ok else "FAIL",
                             "" if ok else "  <- %r" % (detail,)))
    if failed:
        print("FAILED %d/%d" % (len(failed), len(checks)))
        return 1
    print("OK health_monitor checks=%d failed=0" % len(checks))
    return 0


if __name__ == "__main__":
    sys.exit(main())
