#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""故障注入回归：看门狗、MQTT 下行、Modbus 从站、审计链的坏输入/坏依赖。"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "project" / "gateway"))

import audit_chain as AC  # noqa: E402
import mqtt_cmd as MC  # noqa: E402
import watchdog as WD  # noqa: E402
from modbus_slave_service import RegisterMap, handle_pdu  # noqa: E402

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, detail)


class Runner:
    def __init__(self, states, enabled=True, restart_rc=0):
        self.states = dict(states)
        self.enabled = enabled
        self.restart_rc = restart_rc
        self.calls = []

    def __call__(self, action, unit):
        self.calls.append((action, unit))
        if action == "is-active":
            return (0, self.states.get(unit, "inactive")) if self.states.get(unit) == "active" else (1, self.states.get(unit, "inactive"))
        if action == "is-enabled":
            return (0, "enabled") if self.enabled else (1, "disabled")
        if action == "restart":
            return self.restart_rc, "ok" if self.restart_rc == 0 else "boom"
        return 0, ""


def watchdog_case():
    tmp = tempfile.mkdtemp(prefix="gw-fault-")
    path = os.path.join(tmp, "watchdog.json")
    cfg = {"watchdog": {"enabled": True, "cooldown": 120, "units": ["gateway-a", "gateway-b"]}}
    runner = Runner({"gateway-a": "inactive", "gateway-b": "active"})
    out = WD.check(cfg=cfg, runner=runner, state_path=path, now=1000)
    check("watchdog.restart-inactive", out["restarted"] and out["restarted"][0]["unit"] == "gateway-a", out)
    check("watchdog.skip-active", len(out["restarted"]) == 1 and out["checked"] == 2, out)

    runner.calls = []
    out = WD.check(cfg=cfg, runner=runner, state_path=path, now=1010)
    check("watchdog.cooldown", out["restarted"] == [] and any(s["reason"] == "cooldown" for s in out["skipped"]), out)
    check("watchdog.no-restart-in-cooldown", ("restart", "gateway-a") not in runner.calls)

    runner.calls = []
    out = WD.check(cfg={"watchdog": {"enabled": False}}, runner=runner, state_path=path)
    check("watchdog.disabled", out.get("disabled") is True and runner.calls == [], out)

    runner = Runner({"gateway-a": "inactive"}, enabled=False)
    out = WD.check(cfg=cfg, runner=runner, state_path=path, now=5000)
    check("watchdog.not-enabled-skip", out["restarted"] == [] and any(s["reason"] == "not-enabled" for s in out["skipped"]), out)

    runner = Runner({"gateway-a": "inactive", "gateway-b": "active"}, restart_rc=1)
    out = WD.check(cfg=cfg, runner=runner, state_path=path, now=9000)
    check("watchdog.restart-failure-recorded", len(out["failed"]) == 1 and out["restarted"] == [], out)


def mqtt_case():
    check("mqtt.bad-json", _raises(ValueError, lambda: MC.parse_payload("{bad")))
    check("mqtt.bool-rejected", _raises(ValueError, lambda: MC.parse_payload('{"control": true}')))
    check("mqtt.range-rejected", _raises(ValueError, lambda: MC.parse_payload('{"level": 9}')))
    old = MC.build_command("gw/cmd/s1", '{"control": 2}', "gw",
                           now=1000)
    check("mqtt.expired", MC.command_expired(old, now=1000 + 31))
    state = {"keep": 1}
    MC.apply_command(old, state)
    check("mqtt.merge-state", state.get("keep") == 1 and state["control_cmd"]["s1"]["level"] == 2)


def modbus_case():
    cfg = {"protocols": {"modbus_slave": {"enabled": True, "unit_id": 1, "allow_write": False}},
           "modbus": {"slaves": [{"id": "slave-1", "enabled": True}]}}
    rm = RegisterMap(cfg, state_provider=lambda: {"slaves": {"slave-1": {"online": True, "temperature": 1, "pressure": 2, "level": 1}}})
    bad_unit = handle_pdu(b"\x03\x00\x00\x00\x02", rm, unit_id=9, expected_unit=1)
    check("modbus.wrong-unit", bad_unit == b"\x83\x0b", bad_unit)
    readonly = handle_pdu(b"\x06\x00\x04\x00\x02", rm, unit_id=1, expected_unit=1)
    check("modbus.write-disabled", readonly == b"\x86\x04", readonly)
    bad_addr = handle_pdu(b"\x03\x00\x63\x00\x01", rm, unit_id=1, expected_unit=1)
    check("modbus.bad-address", bad_addr == b"\x83\x02", bad_addr)


def audit_case():
    rows = [
        {"id": 1, "action": "a", "detail": None, "prev_hash": "", "entry_hash": ""},
        {"id": 2, "action": "b", "detail": None, "prev_hash": "", "entry_hash": ""},
    ]
    rows[0]["entry_hash"] = AC.entry_hash(rows[0], "")
    rows[1]["prev_hash"] = rows[0]["entry_hash"]
    rows[1]["entry_hash"] = AC.entry_hash(rows[1], rows[1]["prev_hash"])
    check("audit.chain-ok", AC.verify_rows(rows)["ok"])
    rows[1]["action"] = "tampered"
    out = AC.verify_rows(rows)
    check("audit.tamper-detected", not out["ok"] and out["broken_at"] == 2, out)


def _raises(exc, fn):
    try:
        fn()
        return False
    except exc:
        return True
    except Exception:
        return False


def main():
    watchdog_case()
    mqtt_case()
    modbus_case()
    audit_case()
    print("FAULT_INJECTION_RESULT %d %d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
