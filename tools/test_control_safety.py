#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0 控制安全测试：回读、变化写、心跳、离线安全值、报警生命周期、webhook 队列。"""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "project", "gateway")
sys.path.insert(0, GW)

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


class Resp(object):
    def __init__(self, regs):
        self.registers = regs

    def isError(self):
        return False


class Fake(object):
    def __init__(self):
        self.regs = {0: 255, 1: 42, 10: 0, 20: 0}
        self.writes = []
        self.connect_ok = True
        self.stuck = False

    def connect(self):
        return self.connect_ok

    def close(self):
        pass

    def read_holding_registers(self, address=0, count=1, unit=1):
        return Resp([self.regs.get(address + i, 0) for i in range(count)])

    def write_register(self, address=0, value=0, unit=1):
        self.writes.append((address, value))
        if not self.stuck:
            self.regs[address] = value
        return Resp([])


def main():
    tmp = os.path.join(tempfile.gettempdir(), "gw-safety-" + os.urandom(4).hex())
    os.makedirs(tmp, exist_ok=True)
    cfg = {
        "gateway": {"device_id": "gw-safety", "site": "test"},
        "storage": {"db_path": os.path.join(tmp, "queue.db").replace("\\", "/"),
                    "max_rows": 100},
        "modbus": {"mode": "tcp", "host": "127.0.0.1", "port": 5020, "unit_id": 1,
                   "regs": {"temperature": 0, "pressure": 1, "control": 10}},
        "control": {"safe_level": 0, "safe_on_start": False, "safe_write_on_offline": True,
                    "safe_write_on_exit": False, "verify_readback": True,
                    "write_on_change": True, "heartbeat_register": 20,
                    "heartbeat_period": 5},
        "mqtt": {"host": "127.0.0.1", "port": 1883, "topic_prefix": "gateway",
                 "qos": 1},
        "rules": [{"name": "高温", "type": "threshold", "register": "temperature",
                   "op": ">", "value": 60.0, "level": 1}],
        "detect": {"enabled": False}, "vpn": {"enabled": False},
        "database": {"enabled": False},
        "security": {"alert": {"webhook_url": ""}},
    }
    cfg_path = os.path.join(tmp, "config.yaml")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    os.environ["GATEWAY_CONFIG"] = cfg_path
    os.environ["GATEWAY_STATE_PATH"] = os.path.join(tmp, "state.json")

    import control_service as cs
    from notifier import Notifier

    c = Fake()
    check("首次写控制", cs.write_control(c, 1, cs.SLAVES[0]) is True, c.writes)
    check("写入值 1", (10, 1) in c.writes, c.writes)
    n = len(c.writes)
    check("同值不重复写", cs.write_control(c, 1, cs.SLAVES[0]) is False, c.writes)
    check("没有新写", len(c.writes) == n, c.writes)
    cs.write_control(c, 2, cs.SLAVES[0], force=True)
    check("force 写 2", (10, 2) in c.writes, c.writes)
    check("回读成功", c.regs[10] == 2, c.regs[10])

    c.stuck = True
    try:
        cs.write_control(c, 1, cs.SLAVES[0], force=True)
        check("回读不一致报错", False, "未抛")
    except cs.ControlVerifyError as exc:
        check("回读不一致报错", "写=1 读=2" in str(exc), str(exc))
    c.stuck = False

    # 心跳：force 时写控制 + 心跳
    c2 = Fake()
    cs._last.clear()
    cs.write_control(c2, 0, cs.SLAVES[0], force=True)
    check("心跳写 20", (20, 1) in c2.writes, c2.writes)

    # 离线安全值：把 make_client 换成假客户端
    cs.make_client = lambda slave=None: c2
    cs.mark_offline(cs.SLAVES[0], "boom")
    check("离线写安全值 0", (10, 0) in c2.writes, c2.writes)

    # 报警生命周期
    ts1 = "2026-12-12 10:00:00"
    hit = {"rule_name": "高温", "level": 1, "severity": 3,
           "message": "高温(80.5>60.0)", "value": 80.5}
    cs._update_alert_state(cs.SLAVES[0], [hit], ts1)
    st = cs.read_state(cs.STATE_FILE)
    active = st.get("alert_active") or {}
    check("报警状态 1 条", len(active) == 1, active)
    fp = list(active)[0]
    check("报警 fingerprint", fp == "slave-1|高温|1", fp)
    check("报警 count=1", active[fp]["count"] == 1, active[fp])
    ts2 = "2026-12-12 10:00:01"
    cs._update_alert_state(cs.SLAVES[0], [hit], ts2)
    active = (cs.read_state(cs.STATE_FILE).get("alert_active") or {})
    check("报警 count 累加", active[fp]["count"] == 2, active.get(fp))
    cs._update_alert_state(cs.SLAVES[0], [], "2026-12-12 10:00:02")
    active = (cs.read_state(cs.STATE_FILE).get("alert_active") or {})
    check("恢复后清空", active == {}, active)

    # webhook 队列：低等级不发，高等级入队
    got = []
    n = Notifier({"security": {"alert": {"webhook_url": "http://x",
                                          "min_severity": 3, "timeout": 1}}},
                 poster=lambda url, ev, t: got.append(ev) or True)
    check("低等级不发送", n.notify({"severity": 2, "message": "low"}) is False, got)
    check("高等级发送", n.notify({"severity": 3, "message": "high"}) is True, got)
    n.stop()
    check("实际 POST 1 条", len(got) == 1, got)
    n2 = Notifier({"security": {"alert": {"webhook_url": ""}}})
    check("空 URL 不发送", n2.notify({"severity": 3}) is False)

    cs.queue.close()
    shutil.rmtree(tmp, ignore_errors=True)
    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        return 1
    print("OK control_safety passed=%d" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
