#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心服务看门狗: 发现 enabled 但未 active 的 gateway unit 时重启一次。

    python3 /opt/gateway/watchdog.py --once
    python3 /opt/gateway/watchdog.py --loop --interval 30

由 gateway-watchdog.timer 每分钟调用一次；同一 unit 在 cooldown 内不会重复重启，
避免进程反复崩溃时 systemd 被看门狗打成重启风暴。配置在 config.yaml:

    watchdog:
      enabled: true
      cooldown: 120
      units: [gateway-control, gateway-web, gateway-uplink,
              gateway-mqtt-ingest, gateway-health]
"""
import argparse
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, "/opt/gateway")
sys.path.insert(0, "/opt/gateway/vendor")

from common import load_config, STATE_PATH as GW_STATE_PATH  # noqa: E402

DEFAULT_UNITS = (
    "gateway-control",
    "gateway-web",
    "gateway-uplink",
    "gateway-mqtt-ingest",
    "gateway-health",
)
STATE_PATH = os.path.join(os.path.dirname(GW_STATE_PATH), "watchdog.json")
UNIT_TIMEOUT = 15


def log(msg):
    print("[watchdog] %s" % msg, flush=True)


def _systemctl(action, unit):
    """返回 (returncode, stdout+stderr)。超时按失败处理。"""
    try:
        proc = subprocess.run(
            ["systemctl", action, unit],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=UNIT_TIMEOUT, check=False)
        return proc.returncode, proc.stdout.decode("utf-8", "replace").strip()
    except Exception as exc:
        return 1, str(exc)


def _read_state(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (IOError, OSError, ValueError):
        return {}


def _write_state(path, state):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, path)
    except (IOError, OSError) as exc:
        log("状态写入失败: %s" % exc)


def check(cfg=None, runner=None, state_path=STATE_PATH, now=None):
    """执行一次检查。返回 {checked, restarted, skipped, failed, disabled}。"""
    cfg = cfg if cfg is not None else load_config()
    wd = (cfg or {}).get("watchdog") or {}
    if wd.get("enabled", True) is False:
        return {"disabled": True, "checked": 0, "restarted": [], "skipped": [], "failed": []}
    runner = runner or _systemctl
    now = time.time() if now is None else float(now)
    cooldown = max(0, int(wd.get("cooldown") or 120))
    units = wd.get("units") or list(DEFAULT_UNITS)
    state = _read_state(state_path)
    result = {"checked": 0, "restarted": [], "skipped": [], "failed": [], "disabled": False}
    for unit in units:
        unit = str(unit).strip()
        if not unit:
            continue
        result["checked"] += 1
        rc, out = runner("is-active", unit)
        if rc == 0 and out.splitlines()[-1:] == ["active"]:
            continue
        rc_enabled, enabled = runner("is-enabled", unit)
        if rc_enabled != 0 or enabled.splitlines()[-1:] not in (["enabled"], ["static"], ["alias"]):
            result["skipped"].append({"unit": unit, "reason": "not-enabled", "state": out})
            continue
        last = float(state.get(unit) or 0)
        if cooldown and now - last < cooldown:
            result["skipped"].append({"unit": unit, "reason": "cooldown"})
            continue
        rc_restart, restart_out = runner("restart", unit)
        state[unit] = now
        item = {"unit": unit, "state": out, "rc": rc_restart, "output": restart_out}
        if rc_restart == 0:
            result["restarted"].append(item)
            log("restarted %s (was %s)" % (unit, out))
        else:
            result["failed"].append(item)
            log("restart failed %s: %s" % (unit, restart_out))
    _write_state(state_path, state)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="检查一次后退出（默认）")
    parser.add_argument("--loop", action="store_true", help="常驻循环")
    parser.add_argument("--interval", type=int, default=30)
    args = parser.parse_args(argv)
    if args.loop:
        while True:
            result = check()
            log(json.dumps(result, ensure_ascii=False))
            time.sleep(max(5, args.interval))
    result = check()
    log(json.dumps(result, ensure_ascii=False))
    return 0 if not result.get("failed") else 1


if __name__ == "__main__":
    sys.exit(main())
