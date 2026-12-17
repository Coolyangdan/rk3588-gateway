#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MQTT 从机接入（gateway-mqtt-ingest）自测。

覆盖：主题解析、从机筛选、校验（JSON/slave_id/温度/压力/过期）、
规则等级与报警、历史/遥测落库、超时未接入与恢复、开关关闭。
不依赖 broker / MySQL：队列与 DBWriter 用内存假对象。
"""
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
GW = os.path.join(os.path.dirname(HERE), "project", "gateway")
sys.path.insert(0, GW)

import mqtt_ingest_service as M  # noqa: E402

passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print("PASS %s" % name)
    else:
        failed += 1
        print("FAIL %s %s" % (name, detail))


class FakeQueue(object):
    def __init__(self):
        self.items = []

    def enqueue(self, topic, payload):
        self.items.append((topic, payload))


class FakeWriter(object):
    def __init__(self):
        self.items = []

    def submit(self, kind, row):
        self.items.append((kind, row))


def make_cfg(prefix="gateway/rk3588", enabled=True, timeout=5, slaves=None, rules=None):
    return {
        "mqtt": {"topic_prefix": prefix, "ingest_enabled": enabled,
                 "offline_timeout": timeout},
        "modbus": {"slaves": slaves if slaves is not None else [
            {"id": "slave-2", "name": "2号压机", "mode": "mqtt", "enabled": True},
            {"id": "slave-1", "name": "主从机", "mode": "tcp", "enabled": True},
            {"id": "slave-3", "name": "停用机", "mode": "mqtt", "enabled": False},
        ]},
        "rules": rules or [],
        "gateway": {"device_id": "gw-test", "site": "factory-A"},
    }


def payload(sid="slave-2", ts="2026-12-11T18:00:00", t=42.5, p=101.3):
    return json.dumps({"slave_id": sid, "ts": ts, "temperature": t, "pressure": p})


def main():
    base = os.path.join(tempfile.gettempdir(), "gw-mqtt-" + os.urandom(4).hex())
    os.makedirs(base)
    state = os.path.join(base, "state.json")
    topic = "gateway/rk3588/slave/slave-2/telemetry"

    # 1. 主题解析
    check("topic.valid", M.parse_topic(topic, "gateway/rk3588") == "slave-2")
    check("topic.trailing_slash",
          M.parse_topic(topic + "/", "gateway/rk3588/") == "slave-2")
    check("topic.foreign", M.parse_topic("other/slave/slave-2/telemetry",
                                         "gateway/rk3588") is None)
    check("topic.bad_suffix", M.parse_topic("gateway/rk3588/slave/slave-2/state",
                                            "gateway/rk3588") is None)

    # 2. 只选启用的 mqtt 从机
    q, w = FakeQueue(), FakeWriter()
    ing = M.Ingestor(make_cfg(), queue=q, writer=w, state_path=state,
                     clock=lambda: 1000.0)
    check("slaves.only_mqtt_enabled", sorted(ing.slaves) == ["slave-2"], ing.slaves)
    check("slaves.topic", ing.topic("slave-2") == topic, ing.topic("slave-2"))

    # 3. 合法遥测：状态/队列/历史
    ok = ing.handle(topic, payload(), now=1000.0)
    st = M.read_state(state)
    check("ingest.ok", ok is True)
    check("state.online", st["slaves"]["slave-2"]["online"] is True)
    check("state.temperature", st["slaves"]["slave-2"]["temperature"] == 42.5)
    check("queue.telemetry", len(q.items) == 1 and q.items[0][1]["transport"] == "mqtt")
    check("queue.topic", q.items[0][0] == "gateway/rk3588/telemetry")
    check("writer.history", len(w.items) == 1 and w.items[0][0] == "history")
    check("writer.history.slave", w.items[0][1]["slave_id"] == "slave-2")

    # 4. 规则命中：65℃ > 60 → 中等级 + alert 落库
    cfg = make_cfg(rules=[{"name": "高温报警", "type": "threshold",
                           "register": "temperature", "op": ">", "value": 60,
                           "level": 1, "severity": "medium"}])
    q2, w2 = FakeQueue(), FakeWriter()
    ing2 = M.Ingestor(cfg, queue=q2, writer=w2, state_path=state,
                      clock=lambda: 2000.0)
    ok = ing2.handle(topic, payload(ts="2026-12-11T18:00:01", t=65.0), now=2000.0)
    st = M.read_state(state)
    check("alarm.ok", ok is True)
    check("alarm.level", st["slaves"]["slave-2"]["level"] == 1)
    check("alarm.notes", st["slaves"]["slave-2"]["alarms"] == ["高温报警(65.0>60.0)"],
          st["slaves"]["slave-2"]["alarms"])
    alerts = [r for k, r in w2.items if k == "alert"]
    check("alarm.writer", len(alerts) == 1 and alerts[0]["severity"] == 2, alerts)

    # 5. 校验失败一律丢弃
    bad_cases = [
        ("bad.json", "{not json"),
        ("bad.no_slave_id", json.dumps({"temperature": 1, "pressure": 1})),
        ("bad.slave_id_mismatch", payload(sid="slave-1")),
        ("bad.temp_high", payload(t=300.1)),
        ("bad.temp_low", payload(t=-100.1)),
        ("bad.pressure_high", payload(p=10000.1)),
        ("bad.pressure_low", payload(p=-0.1)),
        ("bad.ts", json.dumps({"slave_id": "slave-2", "ts": "昨天",
                               "temperature": 1, "pressure": 1})),
    ]
    for name, raw in bad_cases:
        check(name, ing.handle(topic, raw, now=3000.0) is False)

    # 6. 不是 mqtt 从机 / 停用从机 / 其它主题
    check("reject.tcp_slave", ing.handle("gateway/rk3588/slave/slave-1/telemetry",
                                         payload(sid="slave-1"), now=3000.0) is False)
    check("reject.disabled_slave",
          ing.handle("gateway/rk3588/slave/slave-3/telemetry",
                     payload(sid="slave-3"), now=3000.0) is False)
    check("reject.foreign_topic", ing.handle("gateway/rk3588/telemetry",
                                             payload(), now=3000.0) is False)

    # 7. 过期遥测（比 last_ts 旧）
    check("reject.stale", ing.handle(topic, payload(ts="2026-12-11T17:59:00"),
                                     now=3000.0) is False)

    # 8. 超时 → 未接入；恢复 → 在线
    ing2.watchdog(now=2000.0 + 6)
    st = M.read_state(state)
    entry = st["slaves"]["slave-2"]
    check("offline.marked", entry["online"] is False and entry["error"] == "MQTT 超时",
          entry)
    check("offline.values_cleared",
          entry["temperature"] is None and entry["pressure"] is None, entry)
    check("offline.last_ts_kept", entry["last_ts"] == "2026-12-11T18:00:01", entry)
    check("offline.once", ing2.watchdog(now=2000.0 + 20) is None)
    ok = ing2.handle(topic, payload(ts="2026-12-11T18:00:02", t=1.0, p=1.0),
                     now=2000.0 + 21)
    st = M.read_state(state)
    check("recover.online", ok is True and st["slaves"]["slave-2"]["online"] is True)

    # 9. 开关关闭 / 没有 mqtt 从机
    q3 = FakeQueue()
    off = M.Ingestor(make_cfg(enabled=False), queue=q3, state_path=state,
                     clock=lambda: 4000.0)
    check("disabled.reject", off.handle(topic, payload(), now=4000.0) is False)
    check("disabled.no_queue", q3.items == [])
    empty = M.Ingestor(make_cfg(slaves=[{"id": "s1", "mode": "tcp"}]), queue=q3,
                       state_path=state, clock=lambda: 4000.0)
    check("no_mqtt_slaves", empty.slaves == {}, empty.slaves)

    # 10. 单台 mqtt 从机同步旧版顶层字段（HMI/旧脚本兼容）
    base2 = os.path.join(tempfile.gettempdir(), "gw-mqtt-" + os.urandom(4).hex())
    os.makedirs(base2)
    state2 = os.path.join(base2, "state.json")
    single = M.Ingestor(make_cfg(slaves=[{"id": "slave-1", "name": "主从机",
                                         "mode": "mqtt", "enabled": True}]),
                        queue=FakeQueue(), state_path=state2, clock=lambda: 5000.0)
    single.handle("gateway/rk3588/slave/slave-1/telemetry",
                  payload(sid="slave-1", t=30.0), now=5000.0)
    st = M.read_state(state2)
    check("legacy.online", st.get("online") is True and st.get("temperature") == 30.0, st)
    single.watchdog(now=5000.0 + 6)
    st = M.read_state(state2)
    check("legacy.offline", st.get("online") is False and st.get("error") == "MQTT 超时", st)

    print("OK mqtt_ingest checks=%d failed=%d" % (passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
