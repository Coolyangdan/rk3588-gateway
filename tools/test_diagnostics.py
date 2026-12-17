#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""远程诊断单测：探测、检查、脱敏导出。"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway"))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway", "webui"))

import diagnostics as D  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


class Resp(object):
    def __init__(self, regs=None, error=False):
        self.registers = regs or []
        self._error = error

    def isError(self):
        return self._error


class FakeClient(object):
    def __init__(self, regs=None, connect=True):
        self.regs = regs or {}
        self._connect = connect
        self.closed = False

    def connect(self):
        return self._connect

    def close(self):
        self.closed = True

    def read_holding_registers(self, address=0, count=1, unit=1):
        return Resp([self.regs.get(address + i, 0) for i in range(count)])


class PingProc(object):
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def cfg_one():
    return {
        "gateway": {"device_id": "gw-diag", "site": "test"},
        "modbus": {"mode": "tcp", "host": "127.0.0.1", "port": 5020, "unit_id": 1,
                   "regs": {"temperature": 0, "pressure": 1, "control": 10}},
        "mqtt": {"host": "", "port": 1883},
        "database": {"enabled": False},
        "storage": {"max_rows": 100, "queue_warn_percent": 80},
        "security": {"https": {"enabled": False}},
        "vpn": {"enabled": False},
    }


def patch_services(queue=None, units=None, disk=None):
    D.S.services_status = lambda: units or [
        {"unit": u, "active": "active"} for u in D.S.UNITS]
    D.S.queue_stats = lambda: queue or {
        "rows": 10, "max_rows": 100, "percent": 10.0, "level": "ok",
        "path": "x", "exists": True, "bytes": 1, "spool": {}}
    D.S.system_info = lambda: {"disk": disk or {
        "used_percent": 10.0, "free_bytes": 1000}}
    D.S.host_summary = lambda: {"hostname": "h", "cpu": {}}
    D.S.vpn_status = lambda cfg=None: {"state": "established"}
    D.S.service_logs = lambda unit, lines=100: ["ok line", "password=secret"]


def main():
    cfg = cfg_one()

    # 从机定义：旧写法 + 多从机
    defs = D._slave_defs(cfg)
    check("slaves.one", len(defs) == 1 and defs[0]["id"] == "slave-1")
    cfg2 = cfg_one()
    cfg2["modbus"]["slaves"] = [
        {"id": "a", "mode": "mqtt"},
        {"id": "b", "mode": "tcp", "host": "127.0.0.1", "port": 1502,
         "unit_id": 2, "regs": {"temperature": {"address": 3, "scale": 1}}},
    ]
    defs2 = D._slave_defs(cfg2)
    check("slaves.multi", len(defs2) == 2 and defs2[0]["mode"] == "mqtt")
    check("slaves.merge_regs",
          defs2[1]["regs"]["temperature"]["address"] == 3 and
          defs2[1]["regs"]["pressure"] == 1,
          defs2[1]["regs"])

    # 只读探测
    class Factory(object):
        def __init__(self, client):
            self.client = client

        def __call__(self, slave):
            return self.client

    fc = FakeClient({0: 255, 1: 1013})
    result = D.probe_slave(cfg, "slave-1", client_factory=Factory(fc))
    check("probe.ok", result["ok"] is True, result)
    check("probe.values", result["values"] == {"temperature": 25.5,
                                               "pressure": 101.3}, result["values"])
    check("probe.raw", result["raw"]["temperature"] == [255], result["raw"])
    check("probe.closed", fc.closed is True)
    bad = D.probe_slave(cfg, "slave-1",
                        client_factory=Factory(FakeClient(connect=False)))
    check("probe.connect.fail", bad["ok"] is False and "连接" in bad["error"], bad)
    try:
        D.probe_slave(cfg, "nope")
        check("probe.unknown", False)
    except ValueError:
        check("probe.unknown", True)

    # MQTT 从机探测
    cfg_mqtt = cfg_one()
    cfg_mqtt["modbus"]["slaves"] = [{"id": "m1", "mode": "mqtt", "enabled": True}]
    D.read_state = lambda: {"slaves": {"m1": {"online": True,
                                              "last_ts": "2026-12-12T10:00:00",
                                              "temperature": 42.5,
                                              "error": None}}}
    r = D.probe_slave(cfg_mqtt, "m1")
    check("probe.mqtt", r["ok"] is True and r["values"] == {}, r)
    check("probe.mqtt.age", isinstance(r["age_seconds"], int), r)

    # 检查项
    patch_services()
    checks = {c["key"]: c for c in D.checks(cfg)}
    check("check.config", checks["config"]["ok"] is True)
    check("check.unit.web", checks["unit:gateway-web"]["ok"] is True)
    check("check.db.disabled", checks["database"]["ok"] is True)
    check("check.queue.ok", checks["queue"]["ok"] is True)
    check("check.disk.ok", checks["disk"]["ok"] is True)

    patch_services(queue={"rows": 85, "max_rows": 100, "percent": 85.0,
                          "level": "warn"})
    checks = {c["key"]: c for c in D.checks(cfg)}
    check("check.queue.warn", checks["queue"]["ok"] is False and
          checks["queue"]["severity"] == 1, checks["queue"])
    patch_services(queue={"rows": 99, "max_rows": 100, "percent": 99.0,
                          "level": "critical"})
    checks = {c["key"]: c for c in D.checks(cfg)}
    check("check.queue.critical", checks["queue"]["severity"] == 2, checks["queue"])

    patch_services(units=[{"unit": "gateway-web", "active": "failed"}])
    checks = {c["key"]: c for c in D.checks(cfg)}
    check("check.unit.failed", checks["unit:gateway-web"]["ok"] is False and
          checks["unit:gateway-web"]["severity"] == 3, checks["unit:gateway-web"])

    patch_services(disk={"used_percent": 92.0, "free_bytes": 1})
    checks = {c["key"]: c for c in D.checks(cfg)}
    check("check.disk.high", checks["disk"]["severity"] == 3, checks["disk"])

    cfg_https = cfg_one()
    cfg_https["security"]["https"] = {"enabled": True}
    patch_services()
    checks = {c["key"]: c for c in D.checks(cfg_https)}
    check("check.cert.missing", checks["cert:web"]["ok"] is False, checks["cert:web"])

    # collect
    patch_services(units=[])
    col = D.collect(cfg)
    check("collect.keys", {"time", "version", "device", "services", "queue",
                           "slaves", "checks"} <= set(col), list(col))
    check("collect.slaves", len(col["slaves"]) == 1, col["slaves"])

    # Ping 测试（runner 注入，不访问网络）
    def ping_rejects(target):
        try:
            D.ping_host(target, runner=lambda *a, **k: PingProc())
            return False
        except ValueError:
            return True

    check("ping.validate",
          all(ping_rejects(x) for x in ("", "-c 1", "127.0.0.1;id", "::1", "a b"))
          and not ping_rejects("gateway.local"))

    ping_ok = (
        "PING localhost (127.0.0.1) 56(84) bytes of data.\n"
        "64 bytes from 127.0.0.1: icmp_seq=1 ttl=64 time=0.045 ms\n"
        "64 bytes from 127.0.0.1: icmp_seq=2 ttl=64 time=0.060 ms\n"
        "64 bytes from 127.0.0.1: icmp_seq=3 ttl=64 time=0.055 ms\n"
        "64 bytes from 127.0.0.1: icmp_seq=4 ttl=64 time=0.080 ms\n"
        "--- localhost ping statistics ---\n"
        "4 packets transmitted, 4 received, 0% packet loss, time 3004ms\n"
        "rtt min/avg/max/mdev = 0.045/0.060/0.080/0.010 ms\n")
    seen = {}

    def ping_runner(cmd, **kw):
        seen["cmd"] = cmd
        seen["kw"] = kw
        return PingProc(stdout=ping_ok)

    pres = D.ping_host("localhost", runner=ping_runner)
    check("ping.command",
          seen.get("cmd") == ["ping", "-n", "-c", "4", "-W", "2", "localhost"]
          and seen.get("kw", {}).get("env", {}).get("LC_ALL") == "C"
          and seen.get("kw", {}).get("timeout") == 10.0
          and "shell" not in seen.get("kw", {}), seen)
    check("ping.parse",
          pres["ok"] is True and pres["address"] == "127.0.0.1"
          and pres["sent"] == 4 and pres["received"] == 4
          and pres["packet_loss"] == 0.0
          and pres["min_ms"] == 0.045 and pres["avg_ms"] == 0.060
          and pres["max_ms"] == 0.080 and len(pres["replies"]) == 4
          and pres["replies"][0] == {"seq": 1, "from": "127.0.0.1",
                                     "ttl": 64, "time_ms": 0.045}, pres)

    def ping_fail_runner(cmd, **kw):
        return PingProc(
            stdout="PING 192.0.2.1 (192.0.2.1) 56(84) bytes of data.\n"
                   "--- 192.0.2.1 ping statistics ---\n"
                   "4 packets transmitted, 0 received, 100% packet loss, time 3001ms\n",
            stderr="ping: connect: Network is unreachable\n", returncode=1)

    pf = D.ping_host("192.0.2.1", runner=ping_fail_runner)

    def ping_stats_runner(cmd, **kw):
        return PingProc(
            stdout="PING 192.0.2.1 (192.0.2.1) 56(84) bytes of data.\n"
                   "--- 192.0.2.1 ping statistics ---\n"
                   "4 packets transmitted, 0 received, 100% packet loss, time 3001ms\n",
            returncode=1)

    ps = D.ping_host("192.0.2.1", runner=ping_stats_runner)
    check("ping.failure",
          pf["ok"] is False and pf["sent"] == 4 and pf["received"] == 0
          and pf["packet_loss"] == 100.0 and "unreachable" in pf["error"]
          and ps["ok"] is False and ps["error"] == "未收到任何回复（100% 丢包）", (pf, ps))

    def ping_timeout_runner(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 10)

    pt = D.ping_host("127.0.0.1", runner=ping_timeout_runner)
    check("ping.timeout", pt["ok"] is False and pt["error"] == "Ping 超时", pt)

    def ping_missing_runner(cmd, **kw):
        raise FileNotFoundError("ping")

    pm = D.ping_host("127.0.0.1", runner=ping_missing_runner)
    check("ping.missing", pm["ok"] is False and "无法执行 ping" in pm["error"], pm)

    # 导出脱敏
    cfg_export = cfg_one()
    cfg_export["mqtt"]["password"] = "super-secret"
    cfg_export["fleet"] = {"token": "fleet-secret",
                           "peers": [{"id": "p1", "token": "peer-secret"}]}
    D.read_state = lambda: {"token": "state-secret", "slaves": {"x": {"error": "ok"}}}
    exp = D.export(cfg_export)
    text = str(exp)
    check("export.filename", exp["filename"].startswith("gw-diag-gw-diag-"))
    check("export.config.token.masked", exp["data"]["config"]["fleet"]["token"] == "")
    check("export.peer.token.masked",
          exp["data"]["config"]["fleet"]["peers"][0]["token"] == "")
    check("export.mqtt.password.masked",
          exp["data"]["config"]["mqtt"]["password"] == "")
    check("export.state.token.masked", exp["data"]["state"]["token"] == "")
    check("export.logs.filtered",
          all("password" not in ln for ln in exp["data"]["logs"]["gateway-web"]))
    check("export.no.secret.text", "super-secret" not in text and
          "fleet-secret" not in text and "state-secret" not in text)

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        return 1
    print("OK diagnostics passed=%d" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
