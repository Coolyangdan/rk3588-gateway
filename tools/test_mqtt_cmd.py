#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MQTT 下行命令解析测试。"""
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "project", "gateway"))
import mqtt_cmd as MC
import mqtt_cmd_service as MCS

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


def main():
    p = "gateway/rk3588"
    check("topic.ok", MC.parse_topic(p + "/cmd/s1", p) == "s1")
    check("topic.prefix.leading", MC.parse_topic("/gateway/rk3588/cmd/s1/", "/gateway/rk3588/") == "s1")
    check("topic.bad", MC.parse_topic(p + "/cmd/", p) is None)
    check("topic.nested", MC.parse_topic(p + "/cmd/s1/x", p) is None)
    check("topic.other", MC.parse_topic("other/cmd/s1", p) is None)

    check("payload.control", MC.parse_payload('{"control": 2}') == 2)
    check("payload.level", MC.parse_payload(b'{"level": 0}') == 0)
    check("payload.point", MC.parse_payload('{"point":"control","value":1}') == 1)
    for name, raw in (("payload.bool", '{"control": true}'),
                      ("payload.range", '{"control": 3}'),
                      ("payload.str", '{"control": "x"}'),
                      ("payload.missing", '{"value": 1}'),
                      ("payload.json", "{")):
        try:
            MC.parse_payload(raw)
            check(name, False)
        except ValueError:
            check(name, True)

    cmd = MC.build_command(p + "/cmd/s2", '{"control":1}', p, {"s1", "s2"}, now=1000)
    check("build.ok", cmd["slave_id"] == "s2" and cmd["level"] == 1 and cmd["source"] == "mqtt")
    try:
        MC.build_command(p + "/cmd/s3", '{"control":1}', p, {"s1"})
        check("build.allowed", False)
    except ValueError:
        check("build.allowed", True)

    state = {}
    MC.apply_command(cmd, state)
    check("apply.state", state["control_cmd"]["s2"]["level"] == 1)
    check("apply.source", state["control_cmd"]["s2"]["source"] == "mqtt")
    check("expired.fresh", not MC.command_expired({"ts": cmd["ts"]}, now=1000))
    check("expired.old", MC.command_expired({"ts": "2000-01-01T00:00:00"}, now=time.time()))
    check("expired.bad", MC.command_expired({"ts": "x"}, now=time.time()))
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({}, f)
    svc = MCS.CommandService({
        "mqtt": {"topic_prefix": p},
        "modbus": {"slaves": [{"id": "s1"}]},
        "protocols": {"mqtt_cmd": {"enabled": True}},
    }, state_path=path)
    check("service.handle", svc.handle(p + "/cmd/s1", '{"control": 2}'))
    saved = json.load(open(path, encoding="utf-8"))
    check("service.control_cmd", saved.get("control_cmd", {}).get("s1", {}).get("level") == 2, saved)
    check("service.no.root.replace", "slave_id" not in saved, saved)
    os.unlink(path)
    kw = MCS._tls_kwargs({
        "tls_enabled": True, "mtls_enabled": True,
        "client_ca": "/ca/client.crt", "tls_ca": "/ca/server.crt",
        "client_cert": "/client/gw.crt", "client_key": "/client/gw.key",
        "tls_cert": "/server.crt", "tls_key": "/server.key",
    })
    check("tls.client_fields",
          kw == {"ca_certs": "/ca/client.crt", "certfile": "/client/gw.crt",
                 "keyfile": "/client/gw.key"}, kw)
    kw2 = MCS._tls_kwargs({"tls_enabled": True, "mtls_enabled": True,
                           "tls_ca": "/legacy/ca.crt"})
    kw3 = MCS._tls_kwargs({"tls_enabled": True, "mtls_enabled": True})
    check("tls.fallback",
          kw2.get("ca_certs") == "/legacy/ca.crt"
          and kw2.get("certfile") == "" and kw2.get("keyfile") == ""
          and kw3.get("ca_certs") == "/etc/gateway/tls/ca.crt", (kw2, kw3))
    print("MQTT_CMD_RESULT", PASS, FAIL)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
