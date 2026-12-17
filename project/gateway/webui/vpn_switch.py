#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VPN 认证切换: 快照、应用、校验、失败回滚。

只切配置，不动证书/PSK 内容；失败时恢复 /etc/swanctl 的配置快照并重启
strongSwan，避免把现场留在“半套配置”状态。
"""
import json
import os
import shutil
import subprocess
import time

try:
    from . import vpn_apply as VPN
except ImportError:  # 作为脚本运行（python webui/app.py）
    import vpn_apply as VPN

SWAN_DIR = "/etc/swanctl"
BACKUP_ROOT = "/var/lib/gateway/vpn/backup"
APPLIED_PATH = "/var/lib/gateway/vpn/applied.json"
SWANCTL = "swanctl"


class VpnSwitchError(VPN.VpnApplyError):
    def __init__(self, message, field="", result=None, rolled_back=False):
        VPN.VpnApplyError.__init__(self, message, field)
        self.result = result or {}
        self.rolled_back = bool(rolled_back)


def _swan_dir():
    return os.environ.get("VPN_SWAN_DIR") or SWAN_DIR


def _backup_root():
    return os.environ.get("VPN_BACKUP_ROOT") or BACKUP_ROOT


def _applied_path():
    return os.environ.get("VPN_APPLIED_PATH") or APPLIED_PATH


def _copy(src, dst):
    if not os.path.exists(src):
        return
    if os.path.isdir(src):
        if os.path.isdir(dst):
            shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst)
    else:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)


def snapshot():
    """备份当前 swanctl 配置，返回快照目录。"""
    root = _backup_root()
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(2).hex()
    dst = os.path.join(root, stamp)
    os.makedirs(dst, exist_ok=True)
    swan = _swan_dir()
    _copy(os.path.join(swan, "conf.d"), os.path.join(dst, "conf.d"))
    for name in ("swanctl.conf", "psk.txt"):
        _copy(os.path.join(swan, name), os.path.join(dst, name))
    return dst


def restore(snapshot_dir):
    """恢复快照；只替换配置，不动证书/私钥。"""
    swan = _swan_dir()
    conf = os.path.join(swan, "conf.d")
    src = os.path.join(snapshot_dir, "conf.d")
    if os.path.isdir(conf):
        shutil.rmtree(conf, ignore_errors=True)
    if os.path.isdir(src):
        shutil.copytree(src, conf)
    else:
        os.makedirs(conf, exist_ok=True)
    for name in ("swanctl.conf", "psk.txt"):
        srcf = os.path.join(snapshot_dir, name)
        dstf = os.path.join(swan, name)
        if os.path.isfile(srcf):
            shutil.copy2(srcf, dstf)
        elif os.path.isfile(dstf):
            os.unlink(dstf)


def _restart(runner=None):
    run = runner or subprocess.run
    try:
        run(["systemctl", "restart", "strongswan"], capture_output=True,
            text=True, timeout=30)
        proc = run([SWANCTL, "--load-all"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    out = ((proc.stdout or "") + (proc.stderr or ""))[-2000:]
    return proc.returncode == 0, out


def _check_conns(runner=None):
    run = runner or subprocess.run
    try:
        proc = run([SWANCTL, "--list-conns"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    out = ((proc.stdout or "") + (proc.stderr or ""))[-2000:]
    return proc.returncode == 0, out


def write_applied(auth, mode, path=None):
    path = path or _applied_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = {"auth": auth, "mode": mode, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    tmp = path + ".tmp." + os.urandom(3).hex()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def read_applied(path=None):
    path = path or _applied_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def switch(cfg, dry_run=False, runner=None, checker=None):
    """应用并校验；返回 run_apply 结果 + active_auth/active_mode。

    dry_run 不写盘、不备份，直接走安装脚本的 dry-run。
    """
    if dry_run:
        res = VPN.run_apply(cfg, dry_run=True, runner=runner)
        res["active_auth"] = (cfg.get("vpn") or {}).get("auth")
        res["active_mode"] = (cfg.get("vpn") or {}).get("mode")
        res["rolled_back"] = False
        return res

    snap = snapshot()
    try:
        res = VPN.run_apply(cfg, dry_run=False, runner=runner)
    except VPN.VpnApplyError:
        # 参数错误发生在写盘前，无需回滚
        raise
    except Exception as exc:
        restore(snap)
        _restart(runner)
        raise VpnSwitchError("切换失败，已恢复原配置: %s" % exc,
                             result={"ok": False}, rolled_back=True)

    ok_conns, conns_out = (checker or _check_conns)(runner)
    if not res.get("ok") or not ok_conns:
        restore(snap)
        reload_ok, reload_out = _restart(runner)
        detail = (res.get("output") or "") + "\n" + (conns_out or "")
        raise VpnSwitchError(
            "切换失败，已恢复原配置%s" % ("" if reload_ok else "（重载失败，请检查 strongswan）"),
            result={"ok": False, "output": detail[-4000:],
                    "exit_code": res.get("exit_code"),
                    "reload_output": reload_out},
            rolled_back=True)

    vpn = cfg.get("vpn") or {}
    write_applied(vpn.get("auth"), vpn.get("mode") or "initiator")
    res["active_auth"] = vpn.get("auth")
    res["active_mode"] = vpn.get("mode") or "initiator"
    res["rolled_back"] = False
    return res
