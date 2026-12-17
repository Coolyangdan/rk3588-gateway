#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多从机采集离线测试：不依赖 pymodbus/MySQL/板端。"""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "project", "gateway")
sys.path.insert(0, GW)

import yaml  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


def main():
    tmp = os.path.join(tempfile.gettempdir(), "gw-multi-" + os.urandom(4).hex())
    os.makedirs(tmp, exist_ok=True)
    base = os.path.join(GW, "config.yaml")
    with open(base, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["database"]["enabled"] = False
    cfg["storage"]["db_path"] = os.path.join(tmp, "queue.db")
    cfg.setdefault("control", {})["verify_readback"] = False
    cfg["control"]["safe_write_on_offline"] = False
    cfg["modbus"]["slaves"] = [
        {"id": "slave-1", "name": "1号", "mode": "tcp", "host": "127.0.0.1",
         "port": 15020, "unit_id": 1},
        {"id": "slave-2", "name": "2号", "mode": "tcp", "host": "127.0.0.1",
         "port": 15021, "unit_id": 2},
    ]
    cfg_path = os.path.join(tmp, "config.yaml")
    state_path = os.path.join(tmp, "state.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
    os.environ["GATEWAY_CONFIG"] = cfg_path
    os.environ["GATEWAY_STATE_PATH"] = state_path

    import control_service as cs  # noqa: E402

    check("slaves=2", len(cs.SLAVES) == 2, [s["id"] for s in cs.SLAVES])
    check("slave1.port", cs.SLAVES[0]["port"] == 15020, cs.SLAVES[0])
    check("slave2.unit", cs.SLAVES[1]["unit_id"] == 2, cs.SLAVES[1])

    class FakeClient(object):
        def __init__(self, base):
            self.base = base
            self.last = None

        def read_holding_registers(self, address=0, count=1, unit=1):
            class R(object):
                def __init__(self, regs):
                    self.registers = regs

                def isError(self):
                    return False
            return R([self.base, self.base + 10])

        def write_register(self, address=0, value=0, unit=1):
            self.last = value

            class R(object):
                def isError(self):
                    return False
            return R()

    c1 = FakeClient(255)
    lv1 = cs.poll_once(c1, cs.SLAVES[0])
    c2 = FakeClient(420)
    lv2 = cs.poll_once(c2, cs.SLAVES[1])
    check("level1=0", lv1 == 0, lv1)
    check("level2=0", lv2 == 0, lv2)

    rows = []
    while True:
        batch = cs.queue.fetch(50)
        if not batch:
            break
        rows.extend(json.loads(item["payload"]) for item in batch)
        cs.queue.ack([item["id"] for item in batch])
    check("queue=2", len(rows) == 2, len(rows))
    ids = sorted(r.get("slave_id") for r in rows)
    check("payload.slave_ids", ids == ["slave-1", "slave-2"], ids)
    by_id = {r["slave_id"]: r for r in rows}
    check("slave1.temp", by_id["slave-1"]["temperature"] == 25.5, by_id["slave-1"])
    check("slave2.temp", by_id["slave-2"]["temperature"] == 42.0, by_id["slave-2"])
    check("state.slaves", isinstance(cs.read_state(state_path).get("slaves"), dict),
          cs.read_state(state_path))
    st = cs.read_state(state_path)
    check("state.slave2.online", st["slaves"]["slave-2"]["online"] is True, st["slaves"].get("slave-2"))
    check("state.no_legacy", "temperature" not in st, list(st.keys()))

    cs.mark_offline(cs.SLAVES[1], "boom")
    st = cs.read_state(state_path)
    check("offline.slave2", st["slaves"]["slave-2"]["online"] is False, st["slaves"].get("slave-2"))
    check("offline.keeps.slave1", st["slaves"]["slave-1"]["online"] is True, st["slaves"].get("slave-1"))

    cs.queue.close()
    shutil.rmtree(tmp, ignore_errors=True)
    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        return 1
    print("OK multi_slave passed=%d" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
