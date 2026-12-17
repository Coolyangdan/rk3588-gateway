#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机集成测试: control_service 一轮轮询真的能跑通, 且 telemetry 里带 vpn。

做的事(全部在本机临时目录, 不碰板子):
  1. 生成一份临时 config.yaml(GATEWAY_CONFIG 指过去), db_path 落在临时目录;
  2. import control_service —— 会执行模块级初始化(读配置 + 建 SQLite 队列);
  3. 用假 Modbus 客户端喂寄存器值, 跑 poll_once;
  4. 从 SQLite 队列里把 telemetry 取出来, 断言字段/规则/vpn 注入都对;
  5. 不依赖 pymodbus: poll_once 的 client 是参数, make_client() 只在 main() 里调。

运行: python tools/test_gateway_integration.py
"""
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
GW = os.path.join(ROOT, "project", "gateway")

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  [PASS] %s %s" % (name, detail))
    else:
        FAIL.append(name)
        print("  [FAIL] %s %s" % (name, detail))


TMP = os.path.join(tempfile.gettempdir(), "gw_integ_" + os.urandom(4).hex())
os.makedirs(TMP, exist_ok=True)

CFG = {
    "gateway": {"device_id": "gw-test-01", "site": "unit-test"},
    "storage": {"db_path": os.path.join(TMP, "queue.db").replace("\\", "/"),
                "max_rows": 100},
    "modbus": {"mode": "tcp", "host": "127.0.0.1", "port": 5020, "unit_id": 1,
               "regs": {"temperature": 0, "pressure": 1, "control": 10}},
    "mqtt": {"host": "127.0.0.1", "port": 1883,
             "topic_prefix": "gateway", "qos": 1},
    "rules": [
        {"name": "高温报警", "type": "threshold", "register": "temperature",
         "op": ">", "value": 60.0, "level": 1},
        {"name": "超压停机", "type": "threshold", "register": "pressure",
         "op": ">", "value": 80.0, "level": 2},
        {"name": "连续NG停机", "type": "ng_consecutive", "window": 3, "level": 2},
    ],
    "detect": {"enabled": False, "model": "", "weight": "", "source": ""},
    "vpn": {"enabled": True,
            "status_cmd": "definitely-not-a-command-xyz --list-sas",
            "status_timeout": 2.0, "status_interval": 30,
            "local_net": "192.168.10.0/24", "remote_net": "192.168.20.0/24",
            "remote_gw": ""},
}

CFG_PATH = os.path.join(TMP, "config.yaml")
TMP_STATE = os.path.join(TMP, "state.json")
with open(CFG_PATH, "w", encoding="utf-8") as f:
    f.write(json.dumps(CFG, ensure_ascii=False, indent=2))

os.environ["GATEWAY_CONFIG"] = CFG_PATH
sys.path.insert(0, GW)

import control_service as cs  # noqa: E402

# 隔离共享运行态: 默认 /var/lib/gateway/state.json 可能残留上一轮的 ng_streak,
# 会让正常工况误判成连续 NG。测试只读自己临时目录里的 state。
cs.STATE_FILE = os.path.join(TMP, "state.json").replace("\\", "/")

print("== 1. 模块级初始化 ==")
check("配置读到了(设备号)", cs.DEVICE_ID == "gw-test-01", cs.DEVICE_ID)
_dblist = cs.queue.conn.execute("PRAGMA database_list").fetchall()
_db_file = os.path.normpath(_dblist[0][2]) if _dblist else ""
check("队列建在临时目录", os.path.normpath(CFG["storage"]["db_path"]) == _db_file, _db_file),
check("topic = gateway/telemetry", cs.TOPIC == "gateway/telemetry", cs.TOPIC)
check("VPN_ENABLED=True", cs.VPN_ENABLED is True)


class FakeResp(object):
    def __init__(self, registers=None):
        self.registers = registers or []

    def isError(self):
        return False


class FakeClient(object):
    """假 Modbus 客户端: 只实现 poll_once 用到的两个方法。"""

    def __init__(self, temp_x10=255, press_x10=42):
        self.temp_x10 = temp_x10
        self.press_x10 = press_x10
        self.ctrl = 0
        self.writes = []
        self.reads = []

    def read_holding_registers(self, address=0, count=1, unit=1):
        self.reads.append((address, count, unit))
        span = [0] * count
        for i in range(count):
            addr = address + i
            if addr == 0:
                span[i] = self.temp_x10
            elif addr == 1:
                span[i] = self.press_x10
            elif addr == 10:
                span[i] = self.ctrl
        return FakeResp(span)

    def write_register(self, address=0, value=0, unit=1):
        self.writes.append((address, value, unit))
        if address == 10:
            self.ctrl = value
        return FakeResp()


def drain():
    rows = cs.queue.fetch(limit=100)
    cs.queue.ack([r["id"] for r in rows])
    return [json.loads(r["payload"]) for r in rows]


print("== 2. 正常工况: 25.5度 / 4.2kPa -> level 0 ==")
c1 = FakeClient()
lvl = cs.poll_once(c1)
check("poll_once 返回 0", lvl == 0, lvl)
check("一次往返读完温压 + 1 次控制回读(2 次 read)", len(c1.reads) == 2, c1.reads)
check("控制字写了 0", c1.writes and c1.writes[-1][1] == 0, c1.writes)
p1 = drain()
check("入队 1 条", len(p1) == 1, len(p1))
d = p1[0]
check("温度=25.5", d.get("temperature") == 25.5, d.get("temperature"))
check("压力=4.2", d.get("pressure") == 4.2, d.get("pressure"))
check("level=0", d.get("level") == 0, d.get("level"))
check("alarms 为空", d.get("alarms") == [], d.get("alarms"))
check("time 字段是 ISO 串", len(str(d.get("ts", ""))) == 19, d.get("ts"))
check("vpn 段被注入", "vpn" in d, list(d.keys()))
check("vpn.state=unknown(命令不存在也不许崩)", d["vpn"]["state"] == "unknown",
      d["vpn"].get("state"))

print("== 3. 高温工况: 80.5度 -> level 1(只有温度阈值命中) ==")
c2 = FakeClient(temp_x10=805, press_x10=42)
lvl = cs.poll_once(c2)
check("level=1", lvl == 1, lvl)
d2 = drain()[0]
check("报警文案含 高温报警", any("高温报警" in a for a in d2["alarms"]), d2["alarms"])
check("控制字写 1", c2.writes[-1][1] == 1, c2.writes)

print("== 3b. 双规则同时命中: 80.5度 + 85.5kPa -> level 2 ==")
c2b = FakeClient(temp_x10=805, press_x10=855)
lvl = cs.poll_once(c2b)
check("level=2", lvl == 2, lvl)
d2b = drain()[0]
check("两条报警都在", len(d2b["alarms"]) == 2, d2b["alarms"])
check("控制字写 2", c2b.writes[-1][1] == 2, c2b.writes)

print("== 4. 连续 NG 来自共享 state(detect 写的) ==")
cs.read_state = lambda path=None: {"ng_streak": 3}
c3 = FakeClient()
lvl = cs.poll_once(c3)
check("level=2", lvl == 2, lvl)
d3 = drain()[0]
check("报警文案含 连续NG停机", any("连续NG停机" in a for a in d3["alarms"]), d3["alarms"])
check("控制字写 2", c3.writes[-1][1] == 2, c3.writes)

print("== 5. vpn 关掉时 telemetry 里不该有 vpn 键 ==")
cs.VPN_ENABLED = False
c4 = FakeClient()
cs.poll_once(c4)
d4 = drain()[0]
check("没有 vpn 键", "vpn" not in d4, list(d4.keys()))

print("== 6. 从机读失败要抛 IOError(不能静默) ==")


class BrokenClient(FakeClient):
    def read_holding_registers(self, address=0, count=1, unit=1):
        return None


try:
    cs.poll_once(BrokenClient())
    check("读失败抛异常", False, "没抛")
except IOError as e:
    check("读失败抛 IOError", True, str(e)[:50])

cs.queue.close()
shutil.rmtree(TMP, ignore_errors=True)

print()
print("结果: %d 项通过, %d 项失败" % (len(PASS), len(FAIL)))
if FAIL:
    print("失败项: " + ", ".join(FAIL))
    sys.exit(1)
print("P0-INTEGRATION: PASS (%d/%d)" % (len(PASS), len(PASS)))
