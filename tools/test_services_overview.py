#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""总览数据自检：主机资源 host_summary / CPU 利用率 / 从机 connection。

不依赖 MySQL、systemd、板端；Windows 上也能跑（/proc 相关用临时文件替代）。
用法: python tools/test_services_overview.py
"""
import inspect
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "project", "gateway")
sys.path.insert(0, GW)

from webui import handlers, services  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


def main():
    host = services.host_summary()
    need = ["hostname", "kernel", "uptime_seconds", "cpu_count", "cpu", "loadavg",
            "memory", "disk"]
    check("host.keys", all(k in host for k in need),
          "keys=%s" % sorted(host.keys()))
    check("host.identity",
          bool(host.get("hostname")) and isinstance(host.get("uptime_seconds"), int),
          "hostname=%s uptime=%s" % (host.get("hostname"), host.get("uptime_seconds")))

    cpu = host.get("cpu") or {}
    check("host.cpu.shape",
          "count" in cpu and "percent" in cpu and isinstance(cpu.get("loadavg"), list),
          "cpu=%s" % cpu)

    mem = host.get("memory")
    ok_mem = isinstance(mem, dict)
    if mem:
        ok_mem = ok_mem and "total_bytes" in mem and "used_percent" in mem
    check("host.memory.shape", ok_mem, "memory=%s" % mem)

    disk = host.get("disk") or {}
    check("host.disk",
          int(disk.get("total_bytes") or 0) > 0 and 0 <= float(disk.get("used_percent") or 0) <= 100,
          "disk=%s%%" % disk.get("used_percent"))

    fd, path = tempfile.mkstemp(suffix=".meminfo")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        f.write("MemTotal:       1000 kB\nMemAvailable:    500 kB\n")
    info = services._meminfo(path)
    os.unlink(path)
    check("meminfo.percent", info.get("used_percent") == 50.0, "info=%s" % info)
    check("meminfo.used_bytes", info.get("used_bytes") == 512000, "info=%s" % info)

    fd, stat = tempfile.mkstemp(suffix=".stat")
    os.close(fd)

    def write_cpu(line):
        with open(stat, "w", encoding="utf-8") as f:
            f.write(line + "\n")

    write_cpu("cpu 100 0 100 800 0 0 0")
    first = services._cpu_percent(stat)
    write_cpu("cpu 400 0 300 1300 0 0 0")
    second = services._cpu_percent(stat)
    os.unlink(stat)
    check("cpu.first_none", first is None, "first=%s" % first)
    check("cpu.second_50", second == 50.0, "second=%s" % second)
    check("cpu.missing_none", services._cpu_percent(os.path.join(tempfile.gettempdir(),
                                                                "no-such-proc-stat")) is None)

    check("connection.online", services.slave_connection({"online": True}) == "online")
    check("connection.unreachable", services.slave_connection({"online": False}) == "unreachable")

    merged = handlers._merge_slave(
        {"id": "slave-1", "name": "主从机"},
        {"slaves": {"slave-1": {"online": False, "last_ts": "2026-12-10T17:37:31"}}})
    check("merge_slave.connection", merged.get("connection") == "unreachable",
          "merged=%s" % merged)
    check("merge_slave.last_ts", merged.get("last_ts") == "2026-12-10T17:37:31",
          "merged=%s" % merged)

    check("handlers.overview.host", "host_summary" in inspect.getsource(handlers.overview))
    check("handlers.bootstrap.host", "host_summary" in inspect.getsource(handlers.board_bootstrap))

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        print("FAILED:", FAIL)
        return 1
    print("OK services_overview checks=%d failed=0" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
