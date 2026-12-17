#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""security_apply 单元测试：不连板、不碰真实 /etc。"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway", "webui"))
import security_apply as SEC  # noqa: E402

checks = []


def check(name, ok, detail=""):
    checks.append((name, bool(ok), detail))


def cfg(**kw):
    base = {"security": {"web": {"enabled": True, "host": "192.168.10.48", "port": 8443,
                                 "cert": "/etc/gateway/tls/web.crt",
                                 "key": "/etc/gateway/tls/web.key",
                                 "allowed_cidrs": "127.0.0.1/32,192.168.10.0/24"},
                        "alert": {}},
            "mqtt": {"topic_prefix": "gateway/rk3588", "tls_enabled": True,
                     "tls_ca": "/etc/gateway/tls/ca.crt", "tls_cert": "", "tls_key": "",
                     "client_ca": "/etc/gateway/tls/ca.crt",
                     "client_cert": "/etc/gateway/tls/gw.crt", "client_key": "/etc/gateway/tls/gw.key",
                     "username": "gateway", "password": "Gw#123456",
                     "slave_username": "slave", "slave_password": "Sl#123456"}}
    for k, v in kw.items():
        base[k] = v
    return base


def main():
    tmp = tempfile.mkdtemp(prefix="sec-")
    ok = SEC.validate(cfg())
    check("validate.ok", ok)
    try:
        SEC.validate({"security": {"web": {"enabled": True}}})
        check("validate.missing", False)
    except SEC.SecurityError as exc:
        check("validate.missing", exc.field == "security.web.host")
    single = cfg()
    single["security"]["web"]["allowed_cidrs"] = "192.168.10.46"
    check("validate.allowed_single_ip", bool(SEC.validate(single)))
    bad = cfg()
    bad["security"]["web"]["allowed_cidrs"] = "not-an-ip"
    try:
        SEC.validate(bad)
        check("validate.allowed_bad", False)
    except SEC.SecurityError as exc:
        check("validate.allowed_bad", exc.field == "security.web.allowed_cidrs")
    empty = cfg()
    empty["security"]["web"]["allowed_cidrs"] = ""
    try:
        SEC.validate(empty)
        check("validate.allowed_empty", False)
    except SEC.SecurityError as exc:
        check("validate.allowed_empty", exc.field == "security.web.allowed_cidrs")
    acl = SEC.render_acl(cfg())
    check("acl.gateway", "topic readwrite gateway/rk3588/#" in acl)
    check("acl.slave", "topic write gateway/rk3588/slave/+/telemetry" in acl)
    conf = SEC.render_mosquitto(cfg(), tmp)
    check("mosq.8883", "listener 8883 0.0.0.0" in conf)
    check("mosq.cert", os.path.join(tmp, "etc/gateway/tls/web.crt") in conf)
    out = SEC.apply(cfg(), dry_run=True, base=tmp, runner=lambda *a, **k: None)
    check("dry.ok", out.get("ok") and out.get("dry_run"))
    check("dry.no_cert", not os.path.exists(os.path.join(tmp, "etc/gateway/tls/web.crt")))
    check("dry.commands", len(out.get("commands") or []) >= 2)
    restart = out.get("restart") or []
    check("dry.restart", "gateway-mqtt-cmd" in restart and "gateway-health" in restart)
    cert = os.path.join(tmp, "etc/gateway/tls/web.crt")
    key = os.path.join(tmp, "etc/gateway/tls/web.key")
    os.makedirs(os.path.dirname(cert), exist_ok=True)
    with open(cert, "w") as f:
        f.write("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
    with open(key, "w") as f:
        f.write("-----BEGIN PRIVATE KEY-----\nMIIB\n-----END PRIVATE KEY-----\n")
    st = SEC.status(cfg(), tmp)
    check("status.cert", st["web"]["cert"]["present"])
    check("status.key", st["web"]["key_present"])
    up = SEC.upload_cert("/etc/gateway/tls/web.crt", "/etc/gateway/tls/web.key",
                         "-----BEGIN CERTIFICATE-----\nAA\n-----END CERTIFICATE-----",
                         "-----BEGIN PRIVATE KEY-----\nBB\n-----END PRIVATE KEY-----", tmp)
    check("upload.files", os.path.isfile(up["cert"]) and os.path.isfile(up["key"]))
    check("upload.mode", (os.name == "nt") or oct(os.stat(up["key"]).st_mode & 0o777) == "0o600")
    try:
        SEC.upload_cert("/x.crt", "/x.key", "bad", "bad", tmp)
        check("upload.bad", False)
    except SEC.SecurityError as exc:
        check("upload.bad", exc.field == "security.web.cert")

    mtls = cfg()
    mtls["mqtt"]["mtls_enabled"] = True
    mtls["mqtt"]["client_cert"] = ""
    mtls["mqtt"]["client_key"] = ""
    try:
        SEC.validate(mtls)
        check("mtls.validate_missing", False)
    except SEC.SecurityError as exc:
        check("mtls.validate_missing", exc.field == "mqtt.client_cert")
    mtls["mqtt"]["client_cert"] = "/etc/gateway/tls/gw.crt"
    mtls["mqtt"]["client_key"] = "/etc/gateway/tls/gw.key"
    mtls["mqtt"]["mtls_gateway_cn"] = "gateway-01"
    mtls["mqtt"]["mqtts_port"] = 9883
    conf = SEC.render_mosquitto(mtls, tmp)
    check("mtls.require_cert", "require_certificate true" in conf)
    check("mtls.identity", "use_identity_as_username true" in conf)
    check("mtls.port", "listener 9883 0.0.0.0" in conf)
    acl = SEC.render_acl(mtls)
    check("mtls.acl_cn", "user gateway-01" in acl)
    check("mtls.acl_pattern", "pattern write gateway/rk3588/slave/%u/telemetry" in acl)
    st = SEC.status(mtls, tmp)
    check("mtls.status", st["mqtt"]["mtls_enabled"] is True and st["mqtt"]["port"] == 9883)
    try:
        SEC.validate({"mqtt": {"mtls_enabled": True, "mqtts_port": 80, "client_cert": "/a", "client_key": "/b"}})
        check("mtls.port_invalid", False)
    except SEC.SecurityError as exc:
        check("mtls.port_invalid", exc.field == "mqtt.mqtts_port")

    mtls_no_tls = cfg()
    mtls_no_tls["mqtt"]["tls_enabled"] = False
    mtls_no_tls["mqtt"]["mtls_enabled"] = True
    try:
        SEC.validate(mtls_no_tls)
        check("mtls.requires_tls", False)
    except SEC.SecurityError as exc:
        check("mtls.requires_tls", exc.field == "mqtt.tls_enabled")

    legacy_root = os.path.join(tmp, "legacy")
    legacy_path = os.path.join(legacy_root, "etc", "mosquitto", "conf.d", "gateway.conf")
    os.makedirs(os.path.dirname(legacy_path), exist_ok=True)
    with open(legacy_path, "w", encoding="utf-8") as f:
        f.write("listener 1883 0.0.0.0\nallow_anonymous true\n")
    res = SEC.disable_legacy_mosquitto(legacy_root)
    check("legacy.disable",
          bool(res) and not os.path.exists(legacy_path)
          and os.path.isfile(res.get("backup") or "")
          and SEC.disable_legacy_mosquitto(legacy_root) is None,
          str(res))

    failed = [n for n, ok, _ in checks if not ok]
    for name, ok, detail in checks:
        print(("PASS " if ok else "FAIL ") + name + ((" " + detail) if detail and not ok else ""))
    print("SECURITY_APPLY %d/%d" % (len(checks) - len(failed), len(checks)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
