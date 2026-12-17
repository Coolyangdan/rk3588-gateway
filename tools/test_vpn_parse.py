#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机单测: swanctl 状态解析 + read_vpn_status 降级行为。

不装 strongSwan、不碰网络、不需要板子 —— 纯函数测试。
运行: python tools/test_vpn_parse.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "project", "gateway"))

from common import parse_vpn_sas, read_vpn_status  # noqa: E402

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  [PASS] %s %s" % (name, detail))
    else:
        FAIL.append(name)
        print("  [FAIL] %s %s" % (name, detail))


# swanctl --list-sas 的真实输出样本(隧道已建立, 有 1 个 child SA)
UP_TEXT = """gateway-net: #1, ESTABLISHED, IKEv2, e1a2b3c4d5e6f7a8_i* 9f8e7d6c5b4a3210_r
  local  'gateway@atk' @ 192.0.2.121[500]
  remote 'peer@plant' @ 203.0.113.9[500]
  AES_CBC-256/HMAC_SHA2_256_128/PRF_HMAC_SHA2_256/ECP_256
  established 128s ago, rekeying in 3456s
  net-net: #1, reqid 1, INSTALLED, TUNNEL, ESP:AES_GCM_16-256
    installed 120s ago, rekeying in 1200s, expires in 2400s
    in  c1a2b3c4,  123456 bytes,  1024 packets
    out d5e6f7a8,   65432 bytes,   512 packets
    local  192.168.10.0/24
    remote 192.168.20.0/24
"""

IKE_ONLY_TEXT = """gateway-net: #1, ESTABLISHED, IKEv2, e1a2_i* 9f8e_r
  local  'gateway@atk' @ 192.0.2.121[500]
  remote 'peer@plant' @ 203.0.113.9[500]
  AES_CBC-256/HMAC_SHA2_256_128/PRF_HMAC_SHA2_256/ECP_256
  established 5s ago, rekeying in 3595s
"""

CONNECTING_TEXT = """gateway-net: #1, CONNECTING, IKEv2, e1a2_i* 00000000_r
  local  'gateway@atk' @ 192.0.2.121[500]
  remote 'peer@plant' @ 203.0.113.9[500]
"""

print("== 1. parse_vpn_sas: 已建立 ==")
r = parse_vpn_sas(UP_TEXT)
check("state=up", r["state"] == "up", r["state"])
check("sas=1", r["sas"] == 1, r["sas"])
check("established=1", r["established"] == 1, r["established"])
check("children=1", r["children"] == 1, r["children"])
check("bytes_in=123456", r["bytes_in"] == 123456, r["bytes_in"])
check("bytes_out=65432", r["bytes_out"] == 65432, r["bytes_out"])

print("== 2. parse_vpn_sas: 空输出 ==")
r = parse_vpn_sas("")
check("state=down", r["state"] == "down", r["state"])
check("全零", (r["sas"], r["children"], r["bytes_in"]) == (0, 0, 0))

print("== 3. parse_vpn_sas: 只有 IKE, 还没有 child ==")
r = parse_vpn_sas(IKE_ONLY_TEXT)
check("state=establishing", r["state"] == "establishing", r["state"])
check("children=0", r["children"] == 0, r["children"])

print("== 4. parse_vpn_sas: 正在协商 ==")
r = parse_vpn_sas(CONNECTING_TEXT)
check("state=connecting", r["state"] == "connecting", r["state"])

print("== 5. read_vpn_status: 配置里没开 vpn ==")
called = {"n": 0}


def fake_exec(cmd, timeout=2.0):
    called["n"] += 1
    return 0, UP_TEXT


r = read_vpn_status({}, exec_fn=fake_exec)
check("state=disabled", r["state"] == "disabled", r["state"])
check("压根没执行命令", called["n"] == 0, "calls=%d" % called["n"])

r = read_vpn_status({"vpn": {"enabled": False}}, exec_fn=fake_exec)
check("enabled=false 也是 disabled", r["state"] == "disabled", r["state"])
check("仍未执行命令", called["n"] == 0, "calls=%d" % called["n"])

print("== 6. read_vpn_status: 开了 vpn, 命令成功 ==")
seen = {}


def fake_ok(cmd, timeout=2.0):
    seen["cmd"] = cmd
    seen["timeout"] = timeout
    return 0, UP_TEXT


r = read_vpn_status({"vpn": {"enabled": True, "status_cmd": "my-custom-cmd --list",
                             "status_timeout": 1.5}}, exec_fn=fake_ok)
check("state=up", r["state"] == "up", r["state"])
check("命令来自配置", seen.get("cmd") == "my-custom-cmd --list", seen.get("cmd"))
check("超时来自配置", seen.get("timeout") == 1.5, seen.get("timeout"))

print("== 7. read_vpn_status: 命令失败 / 抛异常 都要降级成 unknown, 不能崩 ==")
r = read_vpn_status({"vpn": {"enabled": True}}, exec_fn=lambda c, t=2.0: (255, ""))
check("返回码非0 -> unknown", r["state"] == "unknown", r["state"])

r = read_vpn_status({"vpn": {"enabled": True}}, exec_fn=lambda c, t=2.0: (None, ""))
check("拿不到返回码 -> unknown", r["state"] == "unknown", r["state"])


def boom(cmd, timeout=2.0):
    raise OSError("swanctl 不存在")


r = read_vpn_status({"vpn": {"enabled": True}}, exec_fn=boom)
check("抛异常 -> unknown", r["state"] == "unknown", r["state"])

print("== 8. read_vpn_status: 真实默认命令在本机(没装 strongSwan)应降级 ==")
r = read_vpn_status({"vpn": {"enabled": True, "status_timeout": 3.0}})
check("state in (unknown, down)", r["state"] in ("unknown", "down"), r["state"])

print()
print("结果: %d 项通过, %d 项失败" % (len(PASS), len(FAIL)))
if FAIL:
    print("失败项: " + ", ".join(FAIL))
    sys.exit(1)
print("P0-VPN-PARSE: PASS (%d/%d)" % (len(PASS), len(PASS)))
