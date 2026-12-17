#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IPsec 应用模块离线自测：参数拼装、错误定位、脚本调用与超时。

不依赖板端、strongSwan 或 root；用法: python tools/test_vpn_apply.py
"""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "project", "gateway")
sys.path.insert(0, GW)

from webui import vpn_apply  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


def base_cfg():
    return {"vpn": {
        "enabled": True,
        "auth": "eap-aka",
        "remote_gw": "203.0.113.9",
        "local_id": "0469990000010035",
        "remote_id": "eapaka",
        "remote_net": "0.0.0.0/0",
        "local_net": "192.168.10.0/24",
        "eap_id": "460001234567890",
        "aka_k": "00112233445566778899aabbccddeeff",
        "aka_opc": "ffeeddccbbaa99887766554433221100",
        "ike_proposal": "aes128-sha1-modp1024",
        "esp_proposal": "aes128-sha1-modp1024",
    }}


class Proc(object):
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def main():
    cfg = base_cfg()
    env = vpn_apply.build_env(cfg)
    check("build.env", env["AUTH"] == "eap-aka" and env["MODE"] == "initiator" and
          env["REMOTE_GW"] == "203.0.113.9" and env["EAP_ID"] == "460001234567890" and
          env["AKA_IMSI"] == "460001234567890" and env["DRY_RUN"] == "0", env)
    check("build.env.tokens", env["IKE_PROPOSALS"] == "aes128-sha1-modp1024" and
          env["ESP_PROPOSALS"] == "aes128-sha1-modp1024")
    dry = vpn_apply.build_env({"vpn": dict(cfg["vpn"], enabled=False)}, dry_run=True)
    check("build.env.dry_disabled", dry["DRY_RUN"] == "1")

    bad = base_cfg()
    bad["vpn"]["aka_k"] = ""
    try:
        vpn_apply.build_env(bad)
        check("build.env.missing_k", False, "no raise")
    except vpn_apply.VpnApplyError as exc:
        check("build.env.missing_k", exc.field == "vpn.aka_k", (exc.field, exc.message))

    bad = base_cfg()
    bad["vpn"]["local_net"] = "192.168.10.0"
    try:
        vpn_apply.build_env(bad)
        check("build.env.cidr", False, "no raise")
    except vpn_apply.VpnApplyError as exc:
        check("build.env.cidr", exc.field == "vpn.local_net", exc.field)

    bad = base_cfg()
    bad["vpn"]["eap_id"] = "123"
    try:
        vpn_apply.build_env(bad)
        check("build.env.imsi", False, "no raise")
    except vpn_apply.VpnApplyError as exc:
        check("build.env.imsi", exc.field == "vpn.eap_id", exc.field)

    bad = base_cfg()
    bad["vpn"]["ike_proposal"] = "aes256; rm -rf /"
    try:
        vpn_apply.build_env(bad)
        check("build.env.token", False, "no raise")
    except vpn_apply.VpnApplyError as exc:
        check("build.env.token", exc.field == "vpn.ike_proposal", exc.field)

    tmp = os.path.join(tempfile.gettempdir(), "gw-vpn-" + os.urandom(4).hex())
    os.makedirs(tmp)
    script = os.path.join(tmp, "install-ipsec.sh")
    with open(script, "w", encoding="utf-8") as f:
        f.write("#!/bin/sh\nexit 0\n")
    seen = {}

    def fake_run(argv, env=None, capture_output=None, text=None, timeout=None):
        seen.update({"argv": argv, "env": env, "timeout": timeout})
        return Proc(0, "DRY_RUN=1\n配置已生成\n", "")

    result = vpn_apply.run_apply(cfg, dry_run=True, script=script, runner=fake_run, timeout=7)
    check("run.ok", result["ok"] is True and result["dry_run"] is True and
          result["exit_code"] == 0 and "配置已生成" in result["output"], result)
    check("run.invocation", seen["argv"] == [script] and seen["timeout"] == 7 and
          seen["env"]["DRY_RUN"] == "1" and seen["env"]["AKA_K"].startswith("0011"),
          {k: seen.get(k) for k in ("argv", "timeout")})

    def fail_run(argv, env=None, capture_output=None, text=None, timeout=None):
        return Proc(3, "", "firmware missing\n")

    result = vpn_apply.run_apply(cfg, script=script, runner=fail_run)
    check("run.fail", result["ok"] is False and result["exit_code"] == 3 and
          "firmware missing" in result["output"], result)

    def timeout_run(argv, env=None, capture_output=None, text=None, timeout=None):
        raise subprocess.TimeoutExpired(argv, timeout, output="partial", stderr="slow")

    result = vpn_apply.run_apply(cfg, script=script, runner=timeout_run)
    check("run.timeout", result["ok"] is False and result["timed_out"] is True and
          "partial" in result["output"], result)

    try:
        vpn_apply.run_apply(cfg, script=os.path.join(tmp, "missing.sh"), runner=fake_run)
        check("run.script_missing", False, "no raise")
    except vpn_apply.VpnApplyError as exc:
        check("run.script_missing", exc.field == "vpn" and "不存在" in exc.message, exc.message)

    # ---- PSK / 证书 / 角色 ----
    old_cert_dir = vpn_apply.CERT_DIR
    cert_dir = os.path.join(tempfile.gettempdir(), "gw-vpn-cert-" + os.urandom(4).hex())
    os.makedirs(os.path.join(cert_dir, "x509"))
    os.makedirs(os.path.join(cert_dir, "private"))
    os.makedirs(os.path.join(cert_dir, "x509ca"))
    vpn_apply.CERT_DIR = cert_dir
    try:
        psk_cfg = {"vpn": dict(cfg["vpn"], auth="psk", mode="initiator",
                               psk="S3cret-psk!", remote_gw="203.0.113.9")}
        psk_env = vpn_apply.build_env(psk_cfg)
        check("build.psk", psk_env["AUTH"] == "psk" and psk_env["MODE"] == "initiator"
              and psk_env["VPN_PSK"] == "S3cret-psk!" and psk_env["VPN_PSK_FORCE"] == "1", psk_env)

        resp_cfg = {"vpn": dict(cfg["vpn"], auth="psk", mode="responder",
                                remote_id="%any", psk="S3cret-psk!", remote_gw="")}
        resp_env = vpn_apply.build_env(resp_cfg)
        check("build.psk.responder", resp_env["MODE"] == "responder" and
              resp_env["REMOTE_GW"] == "" and resp_env["REMOTE_ID"] == "%any", resp_env)

        no_gw = {"vpn": dict(cfg["vpn"], auth="psk", mode="initiator", psk="S3cret-psk!", remote_gw="")}
        try:
            vpn_apply.build_env(no_gw)
            check("build.psk.need_gw", False, "no raise")
        except vpn_apply.VpnApplyError as exc:
            check("build.psk.need_gw", exc.field == "vpn.remote_gw", exc.field)

        no_psk = {"vpn": dict(cfg["vpn"], auth="psk", mode="initiator",
                              remote_gw="203.0.113.9")}
        try:
            vpn_apply.build_env(no_psk)
            check("build.psk.missing", False, "no raise")
        except vpn_apply.VpnApplyError as exc:
            check("build.psk.missing", exc.field == "vpn.psk", exc.field)

        with open(os.path.join(cert_dir, "psk.txt"), "w", encoding="utf-8") as f:
            f.write('gateway@atk %any : PSK "existing"\n')
        check("build.psk.existing", vpn_apply.build_env(no_psk)["AUTH"] == "psk")

        cert_cfg = {"vpn": dict(cfg["vpn"], auth="cert", mode="responder", remote_id="%any")}
        try:
            vpn_apply.build_env(cert_cfg)
            check("build.cert.missing", False, "no raise")
        except vpn_apply.VpnApplyError as exc:
            check("build.cert.missing", exc.field == "vpn.cert_local", exc.field)

        for rel in ("x509/gateway.pem", "private/gateway.key", "x509ca/ca.pem"):
            with open(os.path.join(cert_dir, rel), "w", encoding="utf-8") as f:
                f.write("-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----\n")
        cert_env = vpn_apply.build_env(cert_cfg)
        check("build.cert", cert_env["AUTH"] == "cert" and cert_env["MODE"] == "responder"
              and cert_env["POOL_CIDR"] == "10.98.0.0/24"
              and cert_env["LOCAL_CERT"].endswith("gateway.pem"), cert_env)

        bad_mode = {"vpn": dict(cfg["vpn"], auth="psk", mode="sideways", psk="S3cret-psk!")}
        try:
            vpn_apply.build_env(bad_mode)
            check("build.mode", False, "no raise")
        except vpn_apply.VpnApplyError as exc:
            check("build.mode", exc.field == "vpn.mode", exc.field)

        forced = {"vpn": dict(cfg["vpn"], auth="eap-aka", mode="responder")}
        check("build.eap.force_initiator", vpn_apply.build_env(forced)["MODE"] == "initiator")
    finally:
        vpn_apply.CERT_DIR = old_cert_dir

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        print("FAILED: " + ", ".join(FAIL))
        return 1
    print("OK vpn_apply checks=%d failed=0" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
