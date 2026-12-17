#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modbus 协议映射单测：旧配置兼容、类型/字序、缩放、读写功能码。"""
import math
import os
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway"))

import modbus_map as M  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


class Resp(object):
    def __init__(self, regs=None, bits=None, error=False):
        self.registers = regs or []
        self.bits = bits or []
        self._error = error

    def isError(self):
        return self._error


class Fake(object):
    def __init__(self, regs=None, coils=None):
        self.regs = dict(regs or {})
        self.coils = dict(coils or {})
        self.calls = []
        self.writes = []

    def read_holding_registers(self, address=0, count=1, unit=1):
        self.calls.append(("h", address, count, unit))
        return Resp([self.regs.get(address + i, 0) for i in range(count)])

    def read_input_registers(self, address=0, count=1, unit=1):
        self.calls.append(("i", address, count, unit))
        return Resp([self.regs.get(address + i, 0) for i in range(count)])

    def read_coils(self, address=0, count=1, unit=1):
        self.calls.append(("c", address, count, unit))
        return Resp(bits=[self.coils.get(address + i, False) for i in range(count)])

    def write_register(self, address=0, value=0, unit=1):
        self.writes.append(("w6", address, value, unit))
        self.regs[address] = value
        return Resp()

    def write_registers(self, address=0, values=None, unit=1):
        values = list(values or [])
        self.writes.append(("w16", address, values, unit))
        for i, value in enumerate(values):
            self.regs[address + i] = value
        return Resp()

    def write_coil(self, address=0, value=False, unit=1):
        self.writes.append(("w5", address, bool(value), unit))
        self.coils[address] = bool(value)
        return Resp()


def main():
    # 旧整数写法
    regs = M.normalize_regs({"temperature": 0, "pressure": 1, "control": 10})
    check("legacy.temp.scale", regs["temperature"]["scale"] == 0.1, regs["temperature"])
    check("legacy.temp.function", regs["temperature"]["function"] == 3)
    check("legacy.control.function", regs["control"]["function"] == 6)
    check("legacy.control.read", regs["control"]["read_function"] == 3)
    check("legacy.control.scale", regs["control"]["scale"] == 1.0)

    # 16 位
    t = M.normalize_point("temperature", {"address": 0, "type": "uint16", "scale": 0.1})
    check("u16.decode", M.decode_words([425], t) == 42.5, M.decode_words([425], t))
    check("u16.encode", M.encode_value(42.5, t) == [425], M.encode_value(42.5, t))
    check("u16.roundtrip", abs(M.decode_words(M.encode_value(12.3, t), t) - 12.3) < 0.01)

    s = M.normalize_point("temperature", {"address": 0, "type": "int16", "scale": 0.1})
    check("i16.decode.negative", M.decode_words([0xFFE7], s) == -2.5,
          M.decode_words([0xFFE7], s))
    check("i16.encode.negative", M.encode_value(-2.5, s) == [0xFFE7],
          M.encode_value(-2.5, s))

    # 32 位整数四种字序
    u32 = M.normalize_point("pressure", {"address": 0, "type": "uint32", "order": "ABCD",
                                         "scale": 1})
    for order in M.ORDERS:
        spec = M.normalize_point("pressure",
                                 {"address": 0, "type": "uint32", "order": order,
                                  "scale": 1})
        words = M.encode_value(65538, spec)
        check("u32.%s.encode" % order, M.decode_words(words, spec) == 65538,
              (order, words, M.decode_words(words, spec)))
    check("u32.ABCD.words", M.encode_value(65538, u32) == [0x0001, 0x0002],
          M.encode_value(65538, u32))
    c = M.normalize_point("pressure", {"address": 0, "type": "uint32", "order": "CDAB",
                                       "scale": 1})
    check("u32.CDAB.words", M.encode_value(65538, c) == [0x0002, 0x0001])
    b = M.normalize_point("pressure", {"address": 0, "type": "uint32", "order": "BADC",
                                       "scale": 1})
    check("u32.BADC.words", M.encode_value(65538, b) == [0x0100, 0x0200],
          M.encode_value(65538, b))
    d = M.normalize_point("pressure", {"address": 0, "type": "uint32", "order": "DCBA",
                                       "scale": 1})
    check("u32.DCBA.words", M.encode_value(65538, d) == [0x0200, 0x0100],
          M.encode_value(65538, d))

    # float32
    for order in M.ORDERS:
        spec = M.normalize_point("temperature",
                                 {"address": 0, "type": "float32", "order": order,
                                  "scale": 1, "decimals": 2})
        words = M.encode_value(42.5, spec)
        check("f32.%s" % order, abs(M.decode_words(words, spec) - 42.5) < 0.001,
              (order, words))
    check("f32.ABCD.words", M.encode_value(42.5, M.normalize_point(
        "temperature", {"address": 0, "type": "float32", "scale": 1})) ==
        [0x422A, 0x0000])

    # scale / offset
    spec = M.normalize_point("temperature", {"address": 0, "scale": 0.5,
                                             "offset": -10, "decimals": 2})
    check("scale.offset.decode", M.decode_words([100], spec) == 40.0,
          M.decode_words([100], spec))
    check("scale.offset.encode", M.encode_value(40.0, spec) == [100],
          M.encode_value(40.0, spec))

    # 读合并：temperature 0、pressure 1 一次读 2 个
    cfg = {"unit_id": 1, "regs": {"temperature": 0, "pressure": 1}}
    client = Fake({0: 255, 1: 1013})
    values = M.read_points(client, cfg)
    check("read.values", values == {"temperature": 25.5, "pressure": 101.3}, values)
    check("read.grouped", client.calls == [("h", 0, 2, 1)], client.calls)

    # 读输入寄存器
    cfg4 = {"unit_id": 2, "regs": {"temperature": {"address": 3, "function": 4,
                                                   "scale": 0.1}}}
    c4 = Fake({3: 305})
    check("read.input.regs", M.read_points(c4, cfg4) == {"temperature": 30.5})
    check("read.input.function", c4.calls[0][0] == "i", c4.calls)

    # 写 06 / 16 / 05
    cfgw = {"unit_id": 1, "regs": {"temperature": 0,
                                   "control": {"address": 10, "function": 6,
                                               "scale": 1}}}
    cw = Fake({10: 0})
    check("write.06.words", M.write_point(cw, cfgw, "control", 2) == [2])
    check("write.06.call", cw.writes == [("w6", 10, 2, 1)], cw.writes)
    check("write.06.readback", M.read_control(cw, cfgw) == 2)

    cfgw16 = {"unit_id": 1, "regs": {"temperature": 0,
                                     "control": {"address": 10, "function": 16,
                                                 "type": "uint32", "order": "CDAB",
                                                 "scale": 1}}}
    cw16 = Fake({10: 0, 11: 0})
    words = M.write_point(cw16, cfgw16, "control", 65538)
    check("write.16.words", words == [2, 1], words)
    check("write.16.call", cw16.writes[0][0] == "w16", cw16.writes)
    check("write.16.readback", M.read_control(cw16, cfgw16) == 65538)

    cfgc = {"unit_id": 1, "regs": {"temperature": 0,
                                   "control": {"address": 5, "function": 5,
                                               "type": "uint16", "scale": 1}}}
    cc = Fake(coils={5: False})
    check("write.05.words", M.write_point(cc, cfgc, "control", 1) == [1])
    check("write.05.call", cc.writes == [("w5", 5, True, 1)], cc.writes)
    check("write.05.readback", M.read_control(cc, cfgc) == 1)

    # 校验
    bad = [
        ("func.temp.6", {"temperature": {"address": 0, "function": 6}}),
        ("func.control.3", {"control": {"address": 0, "function": 3}}),
        ("scale.zero", {"temperature": {"address": 0, "scale": 0}}),
        ("addr.overflow", {"temperature": {"address": 65535, "type": "uint32"}}),
        ("type.bad", {"temperature": {"address": 0, "type": "bool"}}),
        ("order.bad", {"temperature": {"address": 0, "type": "uint32", "order": "XX"}}),
        ("missing.read", {"control": {"address": 0}}),
        ("unknown.key", {"foo": 1, "temperature": 0}),
    ]
    for name, regs_bad in bad:
        try:
            M.normalize_regs(regs_bad)
            check("invalid.%s" % name, False, "未抛")
        except ValueError as exc:
            check("invalid.%s" % name, True, str(exc))

    # 非法规格不能写
    try:
        M.write_point(cw, cfgw, "temperature", 1)
        check("write.readonly.rejected", False)
    except ValueError as exc:
        check("write.readonly.rejected", "只有控制点" in str(exc), str(exc))

    # 解码字不足
    try:
        M.decode_words([1], M.normalize_point(
            "pressure", {"address": 0, "type": "uint32"}))
        check("decode.short.rejected", False)
    except ValueError as exc:
        check("decode.short.rejected", "数量不足" in str(exc), str(exc))

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        return 1
    print("OK modbus_map passed=%d" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
