#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网关集群：配置、token、批量动作与失败隔离测试。"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway"))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway", "webui"))

import fleet as F  # noqa: E402
import handlers  # noqa: E402

PASS, FAIL = [], []
TOKEN = "a" * 32


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


def base_cfg():
    return {
        "gateway": {"device_id": "gw-master", "site": "A"},
        "modbus": {"mode": "tcp", "host": "127.0.0.1", "port": 5020,
                   "regs": {"temperature": 0, "pressure": 1, "control": 10}},
        "rules": [{"name": "高温", "type": "threshold", "register": "temperature",
                   "op": ">", "value": 60, "level": 1}],
        "fleet": {"enabled": True, "cluster_name": "A", "token": TOKEN,
                  "peers": [{"id": "p1", "name": "一号", "base_url": "http://10.0.0.2:8080",
                             "enabled": True, "verify_tls": True},
                            {"id": "p2", "name": "二号", "base_url": "http://10.0.0.3:8080",
                             "enabled": True, "verify_tls": True}]},
    }


def main():
    # 配置校验 / token 掩码
    cfg = base_cfg()
    clean, errors = handlers._validate_fleet(cfg, {"fleet": {
        "enabled": True, "cluster_name": "B", "token": "",
        "peers": [{"id": "p1", "name": "1", "base_url": "http://10.0.0.9:8080"}]}})
    check("validate.ok", not errors, errors)
    check("validate.keep.token", clean["token"] == TOKEN, clean)
    check("validate.peer.token.inherit", clean["peers"][0]["token"] == TOKEN, clean)
    clean2, errors2 = handlers._validate_fleet(cfg, {"fleet": {
        "enabled": True, "token": "", "peers": []}})
    check("validate.empty.peers", not errors2 and clean2["peers"] == [], clean2)
    bad, errs = handlers._validate_fleet({}, {"fleet": {"enabled": True, "token": ""}})
    check("validate.enabled.requires.token", len(errs) == 1 and "令牌" in errs[0]["message"], errs)
    bad, errs = handlers._validate_fleet(cfg, {"fleet": {
        "enabled": True, "token": "",
        "peers": [{"id": "p1", "base_url": "ftp://x"}]}})
    check("validate.url", any("base_url" in e["message"] for e in errs), errs)
    bad, errs = handlers._validate_fleet(cfg, {"fleet": {
        "enabled": True, "token": "",
        "peers": [{"id": "p1", "base_url": "http://x"},
                  {"id": "p1", "base_url": "http://y"}]}})
    check("validate.dup", any("重复" in e["message"] for e in errs), errs)
    masked = handlers.mask_secrets(cfg)
    check("mask.master", masked["fleet"]["token"] == "")
    check("mask.peer", masked["fleet"]["peers"][0]["token"] == "")

    # peer 认证
    hdr = {"X-Fleet-Token": TOKEN}
    check("auth.ok", F.authenticate(cfg, hdr, "GET", "/api/fleet/info"))
    check("auth.bad.token", not F.authenticate(cfg, {"X-Fleet-Token": "b" * 32},
                                                "GET", "/api/fleet/info"))
    check("auth.not.allow", not F.authenticate(cfg, hdr, "POST", "/api/auth/login"))
    check("auth.disabled", not F.authenticate(
        {"fleet": {"enabled": False, "token": TOKEN}}, hdr, "GET", "/api/fleet/info"))
    check("auth.restart.allow", F.authenticate(cfg, hdr, "POST",
                                                "/api/services/gateway-control/restart"))
    check("auth.restart.bad", not F.authenticate(cfg, hdr, "POST",
                                                  "/api/services/../x/restart"))

    # 假 transport
    calls = []

    def fake(peer, method, path, body=None, timeout=F.TIMEOUT):
        calls.append((peer["id"], method, path, body))
        if path == "/api/fleet/info":
            if peer["id"] == "p2":
                return {"ok": False, "error": "unreachable", "latency_ms": 9}
            return {"ok": True, "latency_ms": 3, "data": {
                "device_id": "gw-1", "site": "S1", "version": "0.3.0",
                "cluster_name": "A", "time": "2026-12-12T10:00:00"}}
        if path == "/api/config":
            return {"ok": True, "data": {"config": {
                "modbus": {"slaves": [{"id": "slave-1", "mode": "tcp",
                                       "host": "10.0.0.1", "port": 502,
                                       "unit_id": 1, "regs": {"temperature": 0}}]},
                "rules": [{"name": "old", "type": "threshold",
                           "register": "temperature", "op": ">", "value": 50,
                           "level": 1}]}}}
        if path == "/api/config/validate":
            return {"ok": True, "data": {"valid": True, "clean": body.get("values"),
                                         "errors": [], "restart_units": ["gateway-control"]}}
        if path == "/api/config/save":
            return {"ok": True, "data": {"backup": "config-%s.yaml" % peer["id"],
                                         "restart_units": ["gateway-control"]}}
        if path == "/api/config/apply":
            return {"ok": True, "data": {"results": [
                {"unit": "gateway-control", "ok": True}]}}
        if path == "/api/config/restore":
            return {"ok": True, "data": {"restored": body.get("file"),
                                         "restart_units": ["gateway-control"]}}
        if path.startswith("/api/services/"):
            return {"ok": True, "data": {"unit": "gateway-control", "ok": True}}
        if path == "/api/diagnostics":
            return {"ok": True, "data": {"device": "gw-1", "site": "S1",
                                         "checks": [{"key": "config", "ok": True}],
                                         "queue": {"rows": 0}, "services": []}}
        return {"ok": False, "error": "no fake"}

    orig_request = F.request
    F.request = fake
    F._status_cache.update({"ts": 0.0, "key": None, "data": None})
    peers = F.load_peers(cfg)
    st = F.status(peers, use_cache=False)
    check("status.total", st["total"] == 2, st)
    check("status.partial", st["online"] == 1 and st["peers"][1]["ok"] is False, st)
    st2 = F.status(peers, use_cache=True)
    check("status.cache", len(st2["peers"]) == 2)
    pr = F.probe(peers, ["p1"])
    check("probe.filter", len(pr["peers"]) == 1 and pr["peers"][0]["ok"], pr)
    dg = F.diagnostics(peers, ["p1"])
    check("diagnostics.peer", dg["peers"][0]["checks"][0]["key"] == "config", dg)

    rr = F.restart(peers, ["p1"], "gateway-control")
    check("restart.ok", rr["peers"][0]["ok"] is True, rr)
    try:
        F.restart(peers, ["p1"], "gateway-web")
        check("restart.deny", False)
    except F.FleetError:
        check("restart.deny", True)

    plan = F.config_plan(peers, ["p1"], "rules", cfg)
    check("plan.page", plan["page"] == "rules")
    check("plan.diff", plan["peers"][0]["diff_count"] >= 1, plan["peers"][0])
    old_rules = plan["peers"][0]["diff"][0].get("old") or []
    check("plan.diff.old", bool(old_rules) and old_rules[0].get("name") == "old",
          plan["peers"][0]["diff"][0])
    check("plan.clean", plan["peers"][0]["clean"]["rules"][0]["name"] == "高温",
          plan["peers"][0].get("clean"))
    push = F.config_push(peers, ["p1"], "rules", cfg)
    check("push.ok", push["peers"][0]["ok"] is True, push)
    check("push.backup", push["peers"][0]["backup"] == "config-p1.yaml", push)
    seq = [c[2] for c in calls if c[0] == "p1"][-3:]
    check("push.seq", seq == ["/api/config/validate", "/api/config/save",
                              "/api/config/apply"], seq)
    roll = F.config_rollback(peers, ["p1"], {"p1": "config-p1.yaml"})
    check("rollback.ok", roll["peers"][0]["ok"] is True, roll)
    check("rollback.seq", [c[2] for c in calls if c[0] == "p1"][-2:] ==
          ["/api/config/restore", "/api/config/apply"], calls[-2:])
    try:
        F.action(cfg, {"action": "nope"})
        check("action.unknown", False)
    except F.FleetError:
        check("action.unknown", True)
    try:
        F.action({"fleet": {"enabled": False}}, {"action": "probe"})
        check("action.disabled", False)
    except F.FleetError:
        check("action.disabled", True)

    # 真实 HTTP 握手：token 透传 + 1MB/JSON 限制
    F.request = orig_request
    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen["token"] = self.headers.get("X-Fleet-Token")
            body = json.dumps({"ok": True, "data": {"device_id": "http-1"}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        peer = F.normalize_peer({"id": "h", "base_url": "http://127.0.0.1:%d" % srv.server_port},
                                TOKEN)
        got = F.request(peer, "GET", "/api/fleet/info")
        check("http.request", got["ok"] and got["data"]["device_id"] == "http-1", got)
        check("http.token", seen.get("token") == TOKEN, seen)
    finally:
        srv.shutdown()
        srv.server_close()

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        return 1
    print("OK fleet passed=%d" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
