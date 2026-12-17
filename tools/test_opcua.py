#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OPC UA 只读服务测试：快照归一 + 本机 server/client 读取。"""
import asyncio
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "project", "gateway"))
# 板端/镜像验收时设置 GW_VENDOR=/opt/gateway/vendor，验证解包后的依赖链；
# 本地开发默认沿用 .plan-mode 下的离线依赖。
_vendor = os.environ.get("GW_VENDOR", "")
if _vendor:
    sys.path.insert(0, _vendor)
else:
    sys.path.insert(0, os.path.join(ROOT, ".plan-mode", "p2", "opcua-lib"))
import opcua_server as OS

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


def cfg():
    return {
        "modbus": {"slaves": [{"id": "s1", "enabled": True}, {"id": "s2", "enabled": False}]},
        "protocols": {"opcua": {"enabled": True, "host": "127.0.0.1", "port": 14841,
                                "namespace": "urn:test:gateway", "publish_interval": 0.2}},
    }


STATE = {"slaves": {"s1": {"online": True, "temperature": 25.5,
                           "pressure": float("nan"), "level": 2}}}


async def integration():
    service = OS.GatewayOpcUa(cfg(), provider=lambda: STATE)
    await service.build()
    async with service.server:
        await service.publish()
        from asyncua import Client
        client = Client("opc.tcp://127.0.0.1:14841")
        await client.connect()
        try:
            root = client.get_root_node()
            base = ["0:Objects", "%d:Gateway" % service.idx,
                    "%d:Slaves" % service.idx, "%d:s1" % service.idx]
            temp = await (await root.get_child(base + ["%d:temperature" % service.idx])).read_value()
            press = await (await root.get_child(base + ["%d:pressure" % service.idx])).read_value()
            ctrl = await (await root.get_child(base + ["%d:control" % service.idx])).read_value()
            online = await (await root.get_child(base + ["%d:online" % service.idx])).read_value()
            check("opcua.temp", abs(temp - 25.5) < 1e-6, temp)
            check("opcua.nan", press == 0.0, press)
            check("opcua.control", ctrl == 2, ctrl)
            check("opcua.online", online is True, online)
            slaves_node = await root.get_child(["0:Objects", "%d:Gateway" % service.idx,
                                          "%d:Slaves" % service.idx])
            nodes = await slaves_node.get_children()
            check("opcua.disabled.slave", len(nodes) == 1, len(nodes))
        finally:
            await client.disconnect()


def main():
    snap = OS.snapshot(cfg(), STATE)
    check("snapshot.one", list(snap) == ["s1"], snap)
    check("snapshot.temp", snap["s1"]["temperature"] == 25.5)
    check("snapshot.nan", snap["s1"]["pressure"] == 0.0)
    check("snapshot.control", snap["s1"]["control"] == 2)
    check("snapshot.online", snap["s1"]["online"] is True)
    check("endpoint", OS.endpoint(cfg()) == "opc.tcp://127.0.0.1:14841")
    missing = OS.snapshot(cfg(), {"slaves": {"s1": {"temperature": "x", "level": "bad"}}})
    check("snapshot.bad", missing["s1"]["temperature"] == 0.0 and missing["s1"]["control"] == 0)
    try:
        import asyncua  # noqa: F401
        asyncio.run(integration())
    except ImportError as exc:
        print("SKIP opcua.integration", exc)
    except Exception as exc:
        check("opcua.integration", False, repr(exc))
    print("OPCUA_RESULT", PASS, FAIL)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
