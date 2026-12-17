#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modbus 寄存器协议映射：功能码、字序/字节序、缩放偏移、读写编解码。

设计目标：
- 旧配置 ``regs: {temperature: 0, pressure: 1, control: 10}`` 永久兼容；
- 新配置可以为每个点描述功能码、数据类型、字节序、scale/offset；
- 本模块不依赖 pymodbus，纯函数便于宿主单测；
- 控制服务只依赖这里，Web 校验也复用同一套规则，避免两边漂移。

工程量约定：``value = raw * scale + offset``。温度/压力旧写法默认
scale=0.1（原寄存器口径 x10），控制默认 scale=1。
"""
import math
import struct

READ_KEYS = ("temperature", "pressure")
CONTROL_KEY = "control"
POINT_KEYS = READ_KEYS + (CONTROL_KEY,)

FUNCTIONS = (3, 4, 5, 6, 16)
READ_FUNCTIONS = (3, 4)
WRITE_FUNCTIONS = (5, 6, 16)
TYPES = ("uint16", "int16", "uint32", "int32", "float32")
ORDERS = ("ABCD", "CDAB", "BADC", "DCBA")

_TYPE_WORDS = {"uint16": 1, "int16": 1, "uint32": 2, "int32": 2, "float32": 2}
_TYPE_RANGE = {
    "uint16": (0, 0xFFFF),
    "int16": (-0x8000, 0x7FFF),
    "uint32": (0, 0xFFFFFFFF),
    "int32": (-0x80000000, 0x7FFFFFFF),
}


def _is_num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value in (0, 1, "0", "1", "true", "false", "True", "False"):
        return str(value).lower() in ("1", "true")
    return default


def normalize_point(key, spec):
    """把旧整数或新描述归一成完整描述；非法抛 ValueError。"""
    if key not in POINT_KEYS:
        raise ValueError("不支持的测点: %s" % key)
    if isinstance(spec, bool):
        raise ValueError("寄存器映射不能是布尔值")
    if isinstance(spec, int):
        spec = {"address": spec}
    if not isinstance(spec, dict):
        raise ValueError("寄存器映射必须是整数地址或对象")
    raw = dict(spec)
    try:
        address = int(raw.get("address"))
    except (TypeError, ValueError):
        raise ValueError("address 必须是整数")
    if not 0 <= address <= 65535:
        raise ValueError("address 需 0~65535")
    typ = str(raw.get("type") or "uint16").lower()
    if typ not in TYPES:
        raise ValueError("type 只能是 %s" % "/".join(TYPES))
    if key == CONTROL_KEY:
        function = int(raw.get("function") or 6)
        if function not in WRITE_FUNCTIONS:
            raise ValueError("控制点 function 只能是 5/6/16")
        default_read = 1 if function == 5 else 3
        read_function = int(raw.get("read_function") or default_read)
        if read_function not in (1, 3):
            raise ValueError("控制点 read_function 只能是 1/3")
    else:
        function = int(raw.get("function") or 3)
        if function not in READ_FUNCTIONS:
            raise ValueError("读点 function 只能是 3/4")
        read_function = function
    order = str(raw.get("order") or "ABCD").upper()
    if order not in ORDERS:
        raise ValueError("order 只能是 %s" % "/".join(ORDERS))
    if _TYPE_WORDS[typ] == 1:
        order = "ABCD"          # 16 位无字序，统一保存为默认值
    try:
        scale = float(raw.get("scale", 0.1 if key in READ_KEYS else 1.0))
        offset = float(raw.get("offset", 0.0))
    except (TypeError, ValueError):
        raise ValueError("scale/offset 必须是数字")
    if not math.isfinite(scale) or abs(scale) < 1e-12:
        raise ValueError("scale 不能为 0")
    if abs(scale) > 1000:
        raise ValueError("scale 绝对值不能超过 1000")
    if not math.isfinite(offset) or abs(offset) > 1e6:
        raise ValueError("offset 需在 ±1000000 之间")
    try:
        decimals = int(raw.get("decimals", 1 if key in READ_KEYS else 0))
    except (TypeError, ValueError):
        raise ValueError("decimals 必须是整数")
    if not 0 <= decimals <= 4:
        raise ValueError("decimals 需 0~4")
    unit = str(raw.get("unit") or ("℃" if key == "temperature" else
                                   "kPa" if key == "pressure" else ""))[:16]
    span = _TYPE_WORDS[typ]
    if address + span - 1 > 65535:
        raise ValueError("address + 字长超出 65535")
    return {
        "address": address,
        "function": function,
        "read_function": read_function,
        "type": typ,
        "order": order,
        "scale": scale,
        "offset": offset,
        "decimals": decimals,
        "unit": unit,
        "span": span,
    }


def normalize_regs(regs):
    """归一化整组 regs；缺失的点保持缺失。返回新 dict。"""
    if not isinstance(regs, dict):
        raise ValueError("regs 必须是对象")
    out = {}
    for key in POINT_KEYS:
        if key in regs and regs[key] is not None:
            out[key] = normalize_point(key, regs[key])
    extra = [k for k in regs if k not in POINT_KEYS]
    if extra:
        raise ValueError("不支持的寄存器键: %s" % ", ".join(sorted(extra)))
    if "temperature" not in out and "pressure" not in out:
        raise ValueError("至少配置 temperature 或 pressure")
    return out


def point_span(spec):
    return int(spec.get("span") or _TYPE_WORDS.get(spec.get("type"), 1))


def decode_words(words, spec):
    """把寄存器字列表解码成工程量浮点数。"""
    spec = normalize_point(_key_of(spec), spec) if "span" not in spec else spec
    words = list(words)
    span = point_span(spec)
    if len(words) < span:
        raise ValueError("寄存器数量不足: 需要 %d 个，实际 %d" % (span, len(words)))
    words = [int(w) & 0xFFFF for w in words[:span]]
    typ = spec["type"]
    if span == 1:
        raw = struct.unpack(">H", struct.pack(">H", words[0]))[0]
        if typ == "int16":
            raw = struct.unpack(">h", struct.pack(">H", words[0]))[0]
        elif typ != "uint16":
            raise ValueError("16 位类型不匹配: %s" % typ)
    else:
        if typ not in ("uint32", "int32", "float32"):
            raise ValueError("32 位类型不匹配: %s" % typ)
        a, b = words
        order = spec.get("order", "ABCD")
        if order == "ABCD":
            data = struct.pack(">HH", a, b)
        elif order == "CDAB":
            data = struct.pack(">HH", b, a)
        elif order == "BADC":
            data = struct.pack(">HH", ((a & 0xFF) << 8) | (a >> 8),
                               ((b & 0xFF) << 8) | (b >> 8))
        else:  # DCBA
            data = struct.pack(">HH", ((b & 0xFF) << 8) | (b >> 8),
                               ((a & 0xFF) << 8) | (a >> 8))
        if typ == "float32":
            raw = struct.unpack(">f", data)[0]
        elif typ == "int32":
            raw = struct.unpack(">i", data)[0]
        else:
            raw = struct.unpack(">I", data)[0]
    return raw * float(spec["scale"]) + float(spec["offset"])


def encode_value(value, spec):
    """工程量 -> 寄存器字列表；整数类型四舍五入并做范围校验。"""
    spec = dict(spec)
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ValueError("值必须是数字")
    if not math.isfinite(value):
        raise ValueError("值必须是有限数字")
    raw = (value - float(spec["offset"])) / float(spec["scale"])
    typ = spec["type"]
    if typ == "float32":
        data = struct.pack(">f", raw)
    elif typ in _TYPE_RANGE:
        lo, hi = _TYPE_RANGE[typ]
        iv = int(round(raw))
        if not lo <= iv <= hi:
            raise ValueError("值超出 %s 范围: %s" % (typ, iv))
        if typ in ("uint32", "int32"):
            data = struct.pack(">I" if typ == "uint32" else ">i", iv)
        else:
            data = struct.pack(">H" if typ == "uint16" else ">h", iv)
    else:
        raise ValueError("不支持的类型: %s" % typ)
    if len(data) == 2:
        return [struct.unpack(">H", data)[0]]
    order = spec.get("order", "ABCD")
    hi, lo = struct.unpack(">HH", data)
    if order == "ABCD":
        return [hi, lo]
    if order == "CDAB":
        return [lo, hi]
    if order == "BADC":
        return [((hi & 0xFF) << 8) | (hi >> 8),
                ((lo & 0xFF) << 8) | (lo >> 8)]
    return [((lo & 0xFF) << 8) | (lo >> 8),
            ((hi & 0xFF) << 8) | (hi >> 8)]


def _key_of(spec):
    """给 decode_words 的内部兼容：描述缺 span 时按功能码推断 key。"""
    if spec.get("function") in WRITE_FUNCTIONS or spec.get("read_function") == 1:
        return CONTROL_KEY
    return "temperature"


def _read_block(client, function, start, count, unit):
    if function == 4:
        rr = client.read_input_registers(address=start, count=count, unit=unit)
    else:
        rr = client.read_holding_registers(address=start, count=count, unit=unit)
    if rr is None or getattr(rr, "isError", lambda: False)():
        raise IOError("读寄存器失败: function=%s address=%s count=%s resp=%s"
                      % (function, start, count, rr))
    return [int(v) & 0xFFFF for v in rr.registers]


def _read_coils(client, start, count, unit):
    rr = client.read_coils(address=start, count=count, unit=unit)
    if rr is None or getattr(rr, "isError", lambda: False)():
        raise IOError("读线圈失败: address=%s count=%s resp=%s" % (start, count, rr))
    bits = list(getattr(rr, "bits", []) or [])
    return [1 if b else 0 for b in bits[:count]]


def _clusters(points):
    """同一功能码内按地址聚类，跨度 ≤100 时合并成一次读。"""
    points = sorted(points, key=lambda p: p["address"])
    out = []
    for spec in points:
        addr, span = spec["address"], point_span(spec)
        if out and spec["function"] == out[-1]["function"]:
            last = out[-1]
            last_end = last["start"] + last["count"]
            if addr - last_end <= 4 and (addr + span) - last["start"] <= 100:
                last["points"].append(spec)
                last["count"] = max(last["count"], addr + span - last["start"])
                continue
        out.append({"function": spec["function"], "start": addr,
                    "count": span, "points": [spec]})
    return out


def read_points(client, slave, keys=READ_KEYS):
    """读指定点位，返回 {key: engineering_value}。"""
    return {key: item["value"] for key, item in
            read_points_raw(client, slave, keys).items()}


def read_points_raw(client, slave, keys=READ_KEYS):
    """读指定点位，返回 {key: {"raw": [寄存器字], "value": 工程量}}。"""
    regs = normalize_regs(slave.get("regs") or {})
    selected = [(regs[k], k) for k in keys if k in regs]
    if not selected:
        raise ValueError("没有可读的寄存器映射")
    unit = int(slave.get("unit_id", 1))
    out = {}
    for group in _clusters([spec for spec, _ in selected]):
        words = _read_block(client, group["function"], group["start"],
                            group["count"], unit)
        for spec in group["points"]:
            off = spec["address"] - group["start"]
            raw = words[off:off + point_span(spec)]
            value = decode_words(raw, spec)
            out[_key_for(selected, spec)] = {
                "raw": raw,
                "value": round(value, spec["decimals"]),
            }
    return out


def _key_for(selected, target):
    for spec, key in selected:
        if spec is target:
            return key
    raise KeyError("point not found")


def read_control(client, slave, spec=None):
    """回读控制点；02/04 只读点不允许回读。"""
    regs = normalize_regs(slave.get("regs") or {})
    spec = spec or regs.get(CONTROL_KEY)
    if not spec:
        raise ValueError("没有控制点映射")
    unit = int(slave.get("unit_id", 1))
    func = int(spec.get("read_function") or 3)
    if func == 1:
        words = _read_coils(client, spec["address"], point_span(spec), unit)
    else:
        words = _read_block(client, func, spec["address"], point_span(spec), unit)
    return round(decode_words(words, spec), spec["decimals"])


def write_point(client, slave, key, value):
    """写一个点，返回写入的原始寄存器字列表。"""
    regs = normalize_regs(slave.get("regs") or {})
    spec = regs.get(key)
    if not spec:
        raise ValueError("没有 %s 的映射" % key)
    if key != CONTROL_KEY:
        raise ValueError("只有控制点允许写入")
    words = encode_value(value, spec)
    unit = int(slave.get("unit_id", 1))
    func = int(spec["function"])
    if func == 5:
        if len(words) != 1:
            raise ValueError("线圈控制点必须是 16 位")
        rr = client.write_coil(address=spec["address"],
                               value=bool(words[0]), unit=unit)
    elif func == 6:
        if len(words) != 1:
            raise ValueError("单寄存器写只支持 16 位")
        rr = client.write_register(address=spec["address"],
                                   value=words[0], unit=unit)
    else:
        rr = client.write_registers(address=spec["address"],
                                    values=words, unit=unit)
    if rr is None or getattr(rr, "isError", lambda: False)():
        raise IOError("写控制寄存器失败: function=%s address=%s resp=%s"
                      % (func, spec["address"], rr))
    return words
