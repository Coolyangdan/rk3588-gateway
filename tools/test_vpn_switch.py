#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VPN 切换模块自测：快照、成功、失败回滚、dry-run。"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "project", "gateway")
sys.path.insert(0, GW)

from webui import vpn_apply as VPN      # noqa: E402
from webui import vpn_switch as SW      # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


class Proc(object):
    def __init__(self, code=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = code, out, err


def cfg(auth="psk", mode="initiator"):
    return {"vpn": {"enabled": True, "auth": auth, "mode": mode,
                    "remote_gw": "203.0.113.9", "local_id": "gw@atk",
                    "remote_id": "peer@plant", "local_net": "192.168.10.0/24",
                    "remote_net": "0.0.0.0/0", "psk": "S3cret-psk!",
                    "ike_proposal": "aes128-sha1-modp1024",
                    "esp_proposal": "aes128-sha1-modp1024"}}


def fake_runner(calls):
    def run(argv, **kw):
        calls.append(argv)
        if argv[0] == "swanctl" and "--list-conns" in argv:
            return Proc(0, "gateway-net")
        return Proc(0, "ok")
    return run


def main():
    root = os.path.join(tempfile.gettempdir(), "gw-vpn-switch-" + os.urandom(4).hex())
    swan = os.path.join(root, "swan")
    os.makedirs(os.path.join(swan, "conf.d"))
    with open(os.path.join(swan, "conf.d", "gateway.conf"), "w", encoding="utf-8") as f:
        f.write("old-config\n")
    with open(os.path.join(swan, "psk.txt"), "w", encoding="utf-8") as f:
        f.write('gw@atk %any : PSK "old"\n')

    old = {k: os.environ.get(k) for k in
           ("VPN_SWAN_DIR", "VPN_BACKUP_ROOT", "VPN_APPLIED_PATH")}
    os.environ["VPN_SWAN_DIR"] = swan
    os.environ["VPN_BACKUP_ROOT"] = os.path.join(root, "backup")
    os.environ["VPN_APPLIED_PATH"] = os.path.join(root, "applied.json")
    orig_apply = VPN.run_apply
    calls = []

    def apply_ok(cfg_, dry_run=False, **kw):
        if not dry_run:
            with open(os.path.join(swan, "conf.d", "gateway.conf"), "w", encoding="utf-8") as f:
                f.write("new-config\n")
            with open(os.path.join(swan, "conf.d", "gateway-responder.conf"), "w", encoding="utf-8") as f:
                f.write("new-responder\n")
        return {"ok": True, "dry_run": dry_run, "exit_code": 0, "output": "applied"}

    try:
        VPN.run_apply = apply_ok
        res = SW.switch(cfg(), runner=fake_runner(calls), checker=lambda r: (True, "ok"))
        check("switch.ok", res["ok"] and res["active_auth"] == "psk" and
              not res["rolled_back"], res)
        check("switch.applied", os.path.isfile(os.path.join(root, "applied.json")))
        check("switch.conf", open(os.path.join(swan, "conf.d", "gateway.conf"),
                                  encoding="utf-8").read() == "new-config\n")

        # 失败: 脚本返回 ok=False, 快照必须恢复
        with open(os.path.join(swan, "conf.d", "gateway.conf"), "w", encoding="utf-8") as f:
            f.write("old-config\n")
        extra = os.path.join(swan, "conf.d", "gateway-responder.conf")
        if os.path.exists(extra):
            os.unlink(extra)

        def apply_bad(cfg_, dry_run=False, **kw):
            with open(os.path.join(swan, "conf.d", "gateway.conf"), "w", encoding="utf-8") as f:
                f.write("broken-config\n")
            return {"ok": False, "dry_run": dry_run, "exit_code": 1, "output": "bad config"}

        VPN.run_apply = apply_bad
        try:
            SW.switch(cfg(), runner=fake_runner([]), checker=lambda r: (True, "ok"))
            check("switch.fail_raise", False, "no raise")
        except SW.VpnSwitchError as exc:
            check("switch.fail_raise", exc.rolled_back is True, exc.message)
        check("switch.fail_restored",
              open(os.path.join(swan, "conf.d", "gateway.conf"),
                   encoding="utf-8").read() == "old-config\n")
        check("switch.fail_no_extra",
              not os.path.exists(os.path.join(swan, "conf.d", "gateway-responder.conf")))

        # 异常: 同样恢复
        with open(os.path.join(swan, "conf.d", "gateway.conf"), "w", encoding="utf-8") as f:
            f.write("old-config\n")
        if os.path.exists(extra):
            os.unlink(extra)

        def apply_boom(cfg_, dry_run=False, **kw):
            with open(os.path.join(swan, "conf.d", "gateway.conf"), "w", encoding="utf-8") as f:
                f.write("boom-config\n")
            raise RuntimeError("boom")

        VPN.run_apply = apply_boom
        try:
            SW.switch(cfg(), runner=fake_runner([]), checker=lambda r: (True, "ok"))
            check("switch.exception", False, "no raise")
        except SW.VpnSwitchError as exc:
            check("switch.exception", exc.rolled_back is True and "boom" in exc.message, exc.message)
        check("switch.exception_restored",
              open(os.path.join(swan, "conf.d", "gateway.conf"),
                   encoding="utf-8").read() == "old-config\n")

        # dry-run: 不备份、不写 applied
        VPN.run_apply = apply_ok
        before = os.path.isdir(os.path.join(root, "backup"))
        bcount = len(os.listdir(os.path.join(root, "backup"))) if before else 0
        res = SW.switch(cfg(), dry_run=True, runner=fake_runner([]))
        check("switch.dry", res["ok"] and res["dry_run"] and
              (not before or len(os.listdir(os.path.join(root, "backup"))) == bcount))
    finally:
        VPN.run_apply = orig_apply
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        print("FAILED: " + ", ".join(FAIL))
        return 1
    print("OK vpn_switch checks=%d failed=0" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
