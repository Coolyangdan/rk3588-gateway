#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""看门狗单测（不调用 systemctl）。

    python tools/test_watchdog.py
成功输出: WATCHDOG_RESULT <passed> <failed>
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "project" / "gateway"))

import watchdog  # noqa: E402

PASS = FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name)


class Fake:
    def __init__(self, active=None, enabled=None):
        self.active = set(active or ())
        self.enabled = set(enabled or ())
        self.calls = []

    def __call__(self, action, unit):
        self.calls.append((action, unit))
        if action == "is-active":
            return (0, "active") if unit in self.active else (3, "inactive")
        if action == "is-enabled":
            return (0, "enabled") if unit in self.enabled else (1, "disabled")
        if action == "restart":
            self.active.add(unit)
            return 0, ""
        return 1, "unknown"


def main():
    cfg = {"watchdog": {"enabled": True, "cooldown": 120,
                        "units": ["gateway-web", "gateway-control", "gateway-extra"]}}
    tmp = tempfile.mkdtemp()
    state = os.path.join(tmp, "watchdog.json")
    fake = Fake(active={"gateway-web"}, enabled={"gateway-web", "gateway-control"})
    out = watchdog.check(cfg, runner=fake, state_path=state, now=1000)
    check("active.skip", (("restart", "gateway-web") not in fake.calls))
    check("inactive.enabled.restart", ("restart", "gateway-control") in fake.calls)
    check("inactive.disabled.skip", ("restart", "gateway-extra") not in fake.calls)
    check("restarted.count", len(out["restarted"]) == 1 and out["restarted"][0]["unit"] == "gateway-control")
    check("skipped.not-enabled", any(x["unit"] == "gateway-extra" for x in out["skipped"]))

    fake2 = Fake(active=set(), enabled={"gateway-control"})
    out2 = watchdog.check(cfg, runner=fake2, state_path=state, now=1010)
    check("cooldown.skip", ("restart", "gateway-control") not in fake2.calls)
    check("cooldown.reason", any(x.get("reason") == "cooldown" for x in out2["skipped"]))

    out3 = watchdog.check({"watchdog": {"enabled": False}}, runner=Fake(), state_path=state)
    check("disabled.noop", out3.get("disabled") is True and out3["checked"] == 0)

    check("state.file", os.path.exists(state))
    print("WATCHDOG_RESULT %d %d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
