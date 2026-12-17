#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modbus TCP 从站纯协议/映射测试（不依赖板端 pymodbus）。"""
import json
import os
import struct
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "project", "gateway"))
import modbus_slave_service as MS

PASS = 0
FAIL = 0


def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, detail)


def cfg(enabled=True, allow_write=False):
    return {
        "modbus": {"slaves": [
            {"id": "s1", "name": "一号", "enabled": True},
            {"id": "s2", "name": "二号", "enabled": True},
            {"id": "s3", "enabled": False},
        ]},
        "protocols": {"modbus_slave": {
            "enabled": enabled, "host": "127.0.0.1", "port": 15020,
            "unit_id": 1, "base_address": 100, "slave_stride": 8,
            "allow_write": allow_write,
        }},
    }


def state():
    return {"slaves": {
        "s1": {"online": True, "temperature": 25.5, "pressure": 60.5, "level": 1},
        "s2": {"online": False, "temperature": None, "pressure": 0.0, "level": 0},
    }}


def pdu_read(fc, address, quantity):
    return bytes([fc]) + struct.pack(">HH", address, quantity)


def words(pdu):
    return list(struct.unpack(">" + "H" * ((len(pdu) - 2) // 2), pdu[2:]))


def main():
    m = MS.RegisterMap(cfg(), state_provider=state)
    check("map.enabled", m.enabled and m.port == 15020 and m.unit_id == 1)
    check("map.slaves", [s["id"] for s in m.slaves] == ["s1", "s2"], m.slaves)
    regs = m.registers()
    check("map.count", len(regs) == 16, len(regs))
    check("map.temp.f32", struct.unpack(">f", struct.pack(">HH", regs[0], regs[1]))[0] == 25.5)
    check("map.pressure.f32", struct.unpack(">f", struct.pack(">HH", regs[2], regs[3]))[0] == 60.5)
    check("map.control", regs[4] == 1)
    check("map.online", regs[5] == 1)
    check("map.slave2.none", regs[8] == 0 and regs[9] == 0 and regs[12] == 0)

    r = MS.handle_pdu(pdu_read(3, 100, 6), m, 1, 1)
    check("fc03.length", r[0] == 3 and r[1] == 12 and len(r) == 14, r)
    r4 = MS.handle_pdu(pdu_read(4, 100, 2), m, 1, 1)
    check("fc04.temp", struct.unpack(">f", struct.pack(">HH", *words(r4)))[0] == 25.5)
    bad = MS.handle_pdu(pdu_read(3, 100, 1), m, 2, 1)
    check("unit.mismatch", bad[:2] == bytes([0x83, 0x0B]), bad)
    out = MS.handle_pdu(pdu_read(3, 1, 1), m, 1, 1)
    check("address.out", out[:2] == bytes([0x83, 0x02]), out)
    qty = MS.handle_pdu(pdu_read(3, 100, 0), m, 1, 1)
    check("quantity.zero", qty[:2] == bytes([0x83, 0x03]), qty)
    fc = MS.handle_pdu(bytes([3, 0, 1]), m, 1, 1)
    check("pdu.short", fc[:2] == bytes([0x83, 0x03]), fc)

    denied = MS.handle_pdu(bytes([6]) + struct.pack(">HH", 104, 2), m, 1, 1)
    check("write.denied", denied[:2] == bytes([0x86, 0x04]), denied)

    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state(), f)
    mw = MS.RegisterMap(cfg(allow_write=True), state_path=path,
                        state_provider=lambda: json.load(open(path, encoding="utf-8")))
    ok = MS.handle_pdu(bytes([6]) + struct.pack(">HH", 104, 2), mw, 1, 1)
    check("write.fc06.echo", ok == bytes([6]) + struct.pack(">HH", 104, 2), ok)
    st = json.load(open(path, encoding="utf-8"))
    check("write.state", st.get("control_cmd", {}).get("s1", {}).get("level") == 2, st.get("control_cmd"))
    check("write.source", st.get("control_cmd", {}).get("s1", {}).get("source") == "modbus")
    back = MS.handle_pdu(pdu_read(3, 104, 1), mw, 1, 1)
    check("write.readback.pending", words(back)[0] == 2, words(back))

    badval = MS.handle_pdu(bytes([6]) + struct.pack(">HH", 104, 7), mw, 1, 1)
    check("write.range", badval[:2] == bytes([0x86, 0x03]), badval)
    wrong = MS.handle_pdu(bytes([6]) + struct.pack(">HH", 105, 2), mw, 1, 1)
    check("write.address", wrong[:2] == bytes([0x86, 0x02]), wrong)

    fc16 = bytes([16]) + struct.pack(">HH", 104, 1) + bytes([2]) + struct.pack(">H", 1)
    r16 = MS.handle_pdu(fc16, mw, 1, 1)
    check("write.fc16", r16 == fc16[:5], r16)
    bad16 = bytes([16]) + struct.pack(">HH", 104, 2) + bytes([4]) + struct.pack(">HH", 1, 2)
    check("write.fc16.multi", MS.handle_pdu(bad16, mw, 1, 1)[:2] == bytes([0x90, 0x03]))
    unsupported = MS.handle_pdu(bytes([1, 0, 0, 0, 1]), m, 1, 1)
    check("unsupported.fc", unsupported[:2] == bytes([0x81, 0x01]), unsupported)

    os.unlink(path)
    print("MODBUS_SLAVE_RESULT", PASS, FAIL)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
