#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VPN 证书模块自测：PEM 校验、状态、备份、生成（openssl 用 fake）。"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "project", "gateway")
sys.path.insert(0, GW)

from webui import vpn_certs as C  # noqa: E402

PASS, FAIL = [], []
CERT_PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
KEY_PEM = "-----BEGIN PRIVATE KEY-----\nMIIB\n-----END PRIVATE KEY-----\n"


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


class Proc(object):
    def __init__(self, code=0, out=b"", err=b""):
        self.returncode, self.stdout, self.stderr = code, out, err


def fake_runner(kind):
    def run(argv, **kw):
        if "x509" in argv:
            return Proc(0, b"subject=CN=gateway@atk\nnotAfter=Dec 11 23:59:59 2036 GMT\nFingerprint=AA:BB:CC\n")
        if "pkey" in argv:
            return Proc(0, b"Key is valid\n")
        if kind == "generate":
            return Proc(0, b"certificates generated\n")
        return Proc(0, b"")
    return run


def main():
    root = os.path.join(tempfile.gettempdir(), "gw-vpn-certs-" + os.urandom(4).hex())
    os.makedirs(root)
    old = os.environ.get("VPN_CERT_DIR")
    os.environ["VPN_CERT_DIR"] = root
    try:
        runner = fake_runner("normal")
        try:
            C.save_pem("local", "not a pem", runner=runner)
            check("pem.invalid", False, "no raise")
        except C.VpnCertError as exc:
            check("pem.invalid", "PEM" in exc.message, exc.message)

        try:
            C.save_pem("local", "-----BEGIN CERTIFICATE-----\n" + "A" * 70000, runner=runner)
            check("pem.too_big", False, "no raise")
        except C.VpnCertError as exc:
            check("pem.too_big", "64KB" in exc.message, exc.message)

        try:
            C.save_pem("key", "-----BEGIN ENCRYPTED PRIVATE KEY-----\nX\n", runner=runner)
            check("pem.encrypted", False, "no raise")
        except C.VpnCertError as exc:
            check("pem.encrypted", "口令" in exc.message, exc.message)

        st = C.save_pem("local", CERT_PEM, runner=runner)
        check("save.local", st["local"]["present"] and st["local"]["subject"] == "CN=gateway@atk", st)
        check("save.local.file", os.path.isfile(os.path.join(root, "x509", "gateway.pem")))

        st = C.save_pem("key", KEY_PEM, runner=runner)
        check("save.key", st["key"]["present"], st)
        check("save.key.file", os.path.isfile(os.path.join(root, "private", "gateway.key")))

        C.save_pem("local", CERT_PEM, runner=runner)
        backups = [n for n in os.listdir(os.path.join(root, "x509")) if ".bak." in n]
        check("save.backup", len(backups) >= 1, backups)

        st = C.status(runner=runner)
        check("status.ca_missing", st["ca"]["present"] is False, st)
        check("status.no_key_material", "private" not in str(st), st)

        script = os.path.join(root, "gen.sh")
        with open(script, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 0\n")
        gen = C.generate(force=False, local_id="gateway@atk",
                         script=script, runner=fake_runner("generate"))
        check("generate.ok", gen["ok"] is True and "generated" in gen["output"], gen)
        try:
            C.generate(force=False, script=os.path.join(root, "missing.sh"), runner=fake_runner("generate"))
            check("generate.missing_script", False, "no raise")
        except C.VpnCertError as exc:
            check("generate.missing_script", "不存在" in exc.message, exc.message)
    except C.VpnCertError as exc:
        check("generate.unexpected", False, exc.message)
    finally:
        if old is None:
            os.environ.pop("VPN_CERT_DIR", None)
        else:
            os.environ["VPN_CERT_DIR"] = old

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        print("FAILED: " + ", ".join(FAIL))
        return 1
    print("OK vpn_certs checks=%d failed=0" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
