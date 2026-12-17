#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gateway-opcua —— 只读 OPC UA Server。

节点：
  Objects/Gateway/Slaves/<slave_id>/temperature  (Float, ℃)
  Objects/Gateway/Slaves/<slave_id>/pressure     (Float, kPa)
  Objects/Gateway/Slaves/<slave_id>/control      (UInt16, 0/1/2)
  Objects/Gateway/Slaves/<slave_id>/online       (Boolean)

值来自 state.json；只读（变量不可写）。依赖 asyncua；未安装时服务
会在启动时明确报错，不影响其它网关服务。
"""
import asyncio
import math
import os
import signal
import sys

sys.path.insert(0, "/opt/gateway")
from common import STATE_PATH, get_logger, load_config, read_state

log = get_logger("opcua")


def _settings(cfg):
    return ((cfg or {}).get("protocols") or {}).get("opcua") or {}


def _as_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def snapshot(cfg, state):
    """把 state.json 归一成 {slave_id: {temperature, pressure, control, online}}。"""
    values = (state or {}).get("slaves")
    values = values if isinstance(values, dict) else {}
    out = {}
    for i, raw in enumerate(((cfg or {}).get("modbus") or {}).get("slaves") or []):
        item = dict(raw or {})
        if not item.get("enabled", True):
            continue
        sid = str(item.get("id") or "slave-%d" % (i + 1))
        cur = values.get(sid)
        cur = cur if isinstance(cur, dict) else {}
        out[sid] = {
            "temperature": _as_float(cur.get("temperature")),
            "pressure": _as_float(cur.get("pressure")),
            "control": int(cur.get("level") or 0) if str(cur.get("level") or "0").isdigit() else 0,
            "online": bool(cur.get("online")),
        }
    return out


def endpoint(cfg):
    p = _settings(cfg)
    return "opc.tcp://%s:%s" % (p.get("host") or "0.0.0.0", int(p.get("port") or 4840))


class GatewayOpcUa:
    def __init__(self, cfg, state_path=None, provider=None, clock=None):
        self.cfg = cfg or {}
        self.settings = _settings(self.cfg)
        self.enabled = bool(self.settings.get("enabled"))
        self.state_path = state_path or os.environ.get("GATEWAY_STATE_PATH") or STATE_PATH
        self.provider = provider
        self.interval = max(0.2, float(self.settings.get("publish_interval") or 1.0))
        self.namespace = str(self.settings.get("namespace") or "urn:rk3588:gateway")
        self.server = None
        self.nodes = {}
        self.idx = None
        self.stop = None

    def _state(self):
        if self.provider is not None:
            try:
                return self.provider() or {}
            except Exception:
                return {}
        return read_state(self.state_path) or {}

    async def build(self):
        from asyncua import Server, ua
        self.server = Server()
        await self.server.init()
        self.server.set_endpoint(endpoint(self.cfg))
        self.server.set_server_name("RK3588 Gateway")
        self.idx = await self.server.register_namespace(self.namespace)
        objects = self.server.nodes.objects
        gateway = await objects.add_object(self.idx, "Gateway")
        slaves = await gateway.add_object(self.idx, "Slaves")
        self.nodes = {}
        for sid in snapshot(self.cfg, self._state()).keys():
            obj = await slaves.add_object(self.idx, sid)
            temp = await obj.add_variable(self.idx, "temperature", 0.0, ua.VariantType.Double)
            press = await obj.add_variable(self.idx, "pressure", 0.0, ua.VariantType.Double)
            control = await obj.add_variable(self.idx, "control", 0, ua.VariantType.UInt16)
            online = await obj.add_variable(self.idx, "online", False, ua.VariantType.Boolean)
            self.nodes[sid] = {"temperature": temp, "pressure": press,
                               "control": control, "online": online}
        return self

    async def publish(self):
        from asyncua import ua
        values = snapshot(self.cfg, self._state())
        for sid, item in values.items():
            nodes = self.nodes.get(sid)
            if not nodes:
                continue
            await nodes["temperature"].write_value(ua.Variant(float(item["temperature"]), ua.VariantType.Double))
            await nodes["pressure"].write_value(ua.Variant(float(item["pressure"]), ua.VariantType.Double))
            await nodes["control"].write_value(ua.Variant(int(item["control"]), ua.VariantType.UInt16))
            await nodes["online"].write_value(ua.Variant(bool(item["online"]), ua.VariantType.Boolean))

    async def run(self):
        if not self.enabled:
            log.info("OPC UA 未启用，退出")
            return 0
        try:
            await self.build()
        except Exception as exc:
            log.error("OPC UA 启动失败: %s", exc)
            return 2
        self.stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.stop.set)
            except (NotImplementedError, RuntimeError):
                pass
        log.info("OPC UA 只读服务 %s namespace=%s slaves=%d",
                 endpoint(self.cfg), self.namespace, len(self.nodes))
        async with self.server:
            while not self.stop.is_set():
                await self.publish()
                try:
                    await asyncio.wait_for(self.stop.wait(), timeout=self.interval)
                except asyncio.TimeoutError:
                    pass
        return 0


def main():
    cfg = load_config()
    service = GatewayOpcUa(cfg)
    if not service.enabled:
        log.info("OPC UA 未启用，退出")
        return 0
    try:
        return asyncio.run(service.run())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
