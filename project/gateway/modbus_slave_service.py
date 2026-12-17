#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gateway-modbus-slave —— 把网关采集到的从机数据开放为 Modbus TCP 从站。

设计要点：
- 只读为主：03/04 读保持/输入寄存器；默认拒绝 06/16 写控制寄存器。
- 寄存器布局固定且可配：base_address + 从机序号*slave_stride
  +0..1 温度 float32(ABCD)，+2..3 压力 float32，+4 控制等级 uint16，+5 在线 uint16。
- 值来自 state.json，不直接碰现场总线；写控制只落 state.control_cmd，
  由控制服务在下一轮执行，避免 SCADA 绕过规则/安全值。
- 不依赖 pymodbus，纯 socketserver，便于板端离线运行与单测。
"""
import json
import math
import os
import signal
import socket
import socketserver
import struct
import sys
import threading
import time

sys.path.insert(0, "/opt/gateway")
from common import STATE_PATH, get_logger, load_config, read_state, update_state

log = get_logger("modbus-slave")
STOP = threading.Event()
MAX_PDU = 253


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _f32_words(value):
    """None/NaN/Inf 统一成 0，避免 SCADA 读到随机噪声。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    if not math.isfinite(number):
        number = 0.0
    raw = struct.pack(">f", number)
    return list(struct.unpack(">HH", raw))


def _state_slaves(state):
    slaves = (state or {}).get("slaves")
    return slaves if isinstance(slaves, dict) else {}


class RegisterMap:
    """把 state.json 映射为一段连续的 16 位寄存器。"""

    def __init__(self, cfg, state_path=None, state_provider=None, writer=None, clock=time.time):
        self.cfg = cfg or {}
        p = ((self.cfg.get("protocols") or {}).get("modbus_slave") or {})
        self.enabled = bool(p.get("enabled"))
        self.host = str(p.get("host") or "0.0.0.0")
        self.port = _as_int(p.get("port"), 15020)
        self.unit_id = _as_int(p.get("unit_id"), 1)
        self.base = max(0, _as_int(p.get("base_address"), 0))
        self.stride = max(6, _as_int(p.get("slave_stride"), 10))
        self.allow_write = bool(p.get("allow_write"))
        self.state_path = state_path or os.environ.get("GATEWAY_STATE_PATH") or STATE_PATH
        self.state_provider = state_provider
        self.writer = writer
        self.clock = clock
        modbus = self.cfg.get("modbus") or {}
        self.slaves = []
        for i, raw in enumerate(modbus.get("slaves") or []):
            item = dict(raw or {})
            if not item.get("enabled", True):
                continue
            self.slaves.append({"id": str(item.get("id") or "slave-%d" % (i + 1)),
                                "name": item.get("name") or ""})
        self.count = max(1, len(self.slaves)) * self.stride

    # ---------- 数据 ----------
    def _state(self):
        if self.state_provider is not None:
            try:
                return self.state_provider() or {}
            except Exception as exc:
                log.warning("读取状态失败: %s", exc)
                return {}
        return read_state(self.state_path) or {}

    def control_address(self, index):
        return self.base + index * self.stride + 4

    def registers(self):
        """返回本从站可读的寄存器列表（长度 = count）。"""
        state = self._state()
        values = _state_slaves(state)
        cmds = state.get("control_cmd") or {}
        regs = [0] * self.count
        for index, slave in enumerate(self.slaves):
            cur = values.get(slave["id"])
            if not isinstance(cur, dict):
                cur = {}
            start = index * self.stride
            regs[start:start + 2] = _f32_words(cur.get("temperature"))
            regs[start + 2:start + 4] = _f32_words(cur.get("pressure"))
            pending = cmds.get(slave["id"]) if isinstance(cmds, dict) else None
            level = pending.get("level") if isinstance(pending, dict) else cur.get("level")
            regs[start + 4] = _as_int(level, 0) & 0xFFFF
            regs[start + 5] = 1 if cur.get("online") else 0
        return regs

    def write_control(self, index, level):
        if not self.allow_write:
            raise PermissionError("Modbus 写控制未启用")
        if not 0 <= level <= 2:
            raise ValueError("控制等级只能是 0/1/2")
        sid = self.slaves[index]["id"]
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.clock()))
        cmd = {"level": int(level), "ts": ts, "source": "modbus",
               "address": self.control_address(index)}
        try:
            update_state(lambda st: st.setdefault("control_cmd", {}).__setitem__(sid, cmd),
                         self.state_path)
        except Exception as exc:
            log.warning("[%s] 控制命令写入失败: %s", sid, exc)
            raise
        if self.writer is not None:
            try:
                self.writer.submit("history", {
                    "ts": ts, "slave_id": sid, "level": int(level),
                    "raw": {"source": "modbus", "control": int(level)},
                })
            except Exception as exc:
                log.warning("[%s] 控制审计写入失败: %s", sid, exc)
        log.info("[%s] Modbus 写控制 level=%s", sid, level)
        return cmd

    # ---------- 协议 ----------
    def _slave_at(self, address):
        if address < self.base or address >= self.base + self.count:
            return None
        offset = address - self.base
        index = offset // self.stride
        if index >= len(self.slaves):
            return None
        return index, offset % self.stride

    def read(self, address, quantity):
        if quantity < 1 or quantity > 125:
            raise ValueError("数量需 1~125")
        if self._slave_at(address) is None or self._slave_at(address + quantity - 1) is None:
            raise IndexError("地址越界")
        regs = self.registers()
        start = address - self.base
        return regs[start:start + quantity]

    def write(self, address, values):
        if len(values) != 1:
            raise ValueError("控制寄存器只接受单个值")
        hit = self._slave_at(address)
        if hit is None or hit[1] != 4:
            raise IndexError("只能写控制寄存器")
        self.write_control(hit[0], int(values[0]))


def _exception(fc, code):
    return bytes([fc | 0x80, code])


def handle_pdu(pdu, regmap, unit_id=None, expected_unit=None):
    """处理一个 Modbus PDU，返回响应 PDU；协议错误抛 ValueError。"""
    if not pdu:
        raise ValueError("空 PDU")
    fc = pdu[0]
    if expected_unit is not None and unit_id not in (expected_unit, 0, 0xFF):
        return _exception(fc, 0x0B)          # gateway target failed to respond
    if fc in (3, 4):
        if len(pdu) != 5:
            return _exception(fc, 0x03)
        address, quantity = struct.unpack(">HH", pdu[1:5])
        try:
            values = regmap.read(address, quantity)
        except IndexError:
            return _exception(fc, 0x02)
        except ValueError:
            return _exception(fc, 0x03)
        body = b"".join(struct.pack(">H", int(v) & 0xFFFF) for v in values)
        return bytes([fc, len(body)]) + body
    if fc == 6:
        if len(pdu) != 5:
            return _exception(fc, 0x03)
        address, value = struct.unpack(">HH", pdu[1:5])
        try:
            regmap.write(address, [value])
        except PermissionError:
            return _exception(fc, 0x04)
        except IndexError:
            return _exception(fc, 0x02)
        except ValueError:
            return _exception(fc, 0x03)
        return pdu
    if fc == 16:
        if len(pdu) < 6:
            return _exception(fc, 0x03)
        address, quantity = struct.unpack(">HH", pdu[1:5])
        byte_count = pdu[5]
        if quantity < 1 or quantity > 123 or byte_count != quantity * 2 or len(pdu) != 6 + byte_count:
            return _exception(fc, 0x03)
        values = list(struct.unpack(">" + "H" * quantity, pdu[6:6 + byte_count]))
        try:
            if quantity != 1:
                raise ValueError("只能写单个控制寄存器")
            regmap.write(address, values)
        except PermissionError:
            return _exception(fc, 0x04)
        except IndexError:
            return _exception(fc, 0x02)
        except ValueError:
            return _exception(fc, 0x03)
        return pdu[:5]
    return _exception(fc, 0x01)


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        map_ = self.server.regmap
        sock = self.request
        sock.settimeout(60)
        while not STOP.is_set():
            try:
                header = self._recv(7)
            except (socket.timeout, ConnectionError):
                return
            if not header:
                return
            tx, proto, length, unit = struct.unpack(">HHHB", header)
            if proto != 0 or not 2 <= length <= 2 + MAX_PDU:
                log.warning("非法 MBAP proto=%s length=%s", proto, length)
                return
            pdu = self._recv(length - 1)
            if pdu is None:
                return
            try:
                resp = handle_pdu(pdu, map_, unit, map_.unit_id)
            except ValueError as exc:
                log.warning("非法请求: %s", exc)
                resp = _exception(pdu[0] if pdu else 0, 0x03)
            payload = struct.pack(">HHHB", tx, 0, len(resp) + 1, unit) + resp
            try:
                sock.sendall(payload)
            except ConnectionError:
                return

    def _recv(self, size):
        buf = b""
        while len(buf) < size:
            chunk = self.request.recv(size - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf


class SlaveServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, regmap):
        self.regmap = regmap
        super().__init__(addr, _Handler)


def main():
    cfg = load_config()
    regmap = RegisterMap(cfg)
    if not regmap.enabled:
        log.info("协议接入未启用，退出")
        return 0
    server = SlaveServer((regmap.host, regmap.port), regmap)

    def stop(*_):
        # 只置位，不要在信号处理器里调用 server.shutdown()：它在主线程
        # 内会等待 serve_forever 退出，形成经典的 shutdown 死锁，导致
        # systemctl stop 卡在 stop-sigterm。handle_request 循环每 0.5s
        # 检查一次 STOP，信号返回后即可正常收尾。
        STOP.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("Modbus TCP 从站监听 %s:%s unit=%s slaves=%d registers=%d",
             regmap.host, regmap.port, regmap.unit_id, len(regmap.slaves), regmap.count)
    server.timeout = 0.5
    try:
        while not STOP.is_set():
            server.handle_request()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
