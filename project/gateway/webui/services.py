#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""系统只读/受控操作封装: systemd、journal、队列、网络、VPN、检测、磁盘、备份。

设计:
- 所有命令走列表参数, 不用 shell=True; unit/文件名必须先过白名单。
- 宿主机(开发机)没有 systemctl/ip 时返回 available=False, 不抛异常,
  这样本机 smoke 测试也能跑。
- 业务数据(MySQL 行数、审计)不放这里, 由 handlers.py 直接查 db。
"""
import glob
import gzip
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common import (BACKUP_DIR, SPOOL_DIR, STATE_PATH, get_logger, load_config,
                    read_vpn_status)
from camera import frame_fresh, read_camera_state
from db import Database, load_db_config

log = get_logger("webui.services")

UNITS = ["gateway-control", "gateway-uplink", "gateway-detect",
         "gateway-mqtt-ingest", "gateway-modbus-slave", "gateway-opcua",
         "gateway-mqtt-cmd", "gateway-web", "mysql", "mosquitto",
         "strongswan", "gateway-health"]
# 中文展示名：HMI 与 Web 均只显示中文，API 仍返回原始 unit。
UNIT_NAMES = {
    "gateway-control": "网关主控",
    "gateway-uplink": "上行链路",
    "gateway-detect": "从机检测",
    "gateway-mqtt-ingest": "从机接入",
    "gateway-modbus-slave": "Modbus 从站",
    "gateway-opcua": "OPC UA 服务",
    "gateway-mqtt-cmd": "MQTT 下行",
    "gateway-web": "网页服务",
    "gateway-health": "健康巡检",
    "mysql": "数据库",
    "mosquitto": "消息服务",
    "strongswan": "组网服务",
}
RESTARTABLE = ["gateway-control", "gateway-uplink", "gateway-detect",
               "gateway-mqtt-ingest", "gateway-modbus-slave", "gateway-opcua",
               "gateway-mqtt-cmd", "mysql", "mosquitto"]
# 允许 Web 开关的单元；gateway-web / mysql / mosquitto / gateway-control 永不可停。
TOGGLEABLE = ["strongswan", "gateway-detect", "gateway-uplink",
              "gateway-modbus-slave", "gateway-opcua", "gateway-mqtt-cmd"]
_toggle_lock = threading.Lock()
BACKUP_KEEP = 10
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


def _has(tool):
    return shutil.which(tool) is not None


def run(cmd, timeout=10, env=None):
    """执行命令, 返回 (rc, stdout, stderr); 文件不存在/-ENOENT 返回 rc=-1。"""
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout, check=False, env=env)
        return proc.returncode, proc.stdout.decode("utf-8", "replace"), \
            proc.stderr.decode("utf-8", "replace")
    except FileNotFoundError:
        return -1, "", "%s 不存在" % cmd[0]
    except subprocess.TimeoutExpired:
        return -2, "", "命令超时(%ss)" % timeout


# ---------------- systemd ----------------
def unit_status(unit):
    out = {"unit": unit, "name": UNIT_NAMES.get(unit, "其他服务"),
           "active": "unknown", "enabled": "unknown", "error": ""}
    if not _has("systemctl"):
        out["error"] = "systemd 不可用"
        return out
    rc, so, se = run(["systemctl", "is-active", unit], timeout=5)
    out["active"] = (so or se).strip() or "unknown"
    rc, so, se = run(["systemctl", "is-enabled", unit], timeout=5)
    out["enabled"] = (so or se).strip() or "unknown"
    return out


def services_status():
    return [unit_status(u) for u in UNITS]


def units_known(unit):
    return unit in UNITS


def restart_unit(unit):
    if unit not in RESTARTABLE:
        raise ValueError("unit 不在重启白名单: %s" % unit)
    rc, so, se = run(["systemctl", "restart", unit], timeout=30)
    return {"unit": unit, "ok": rc == 0, "message": (so or se).strip() or ("rc=%d" % rc)}


def _toggle(unit, action):
    if unit not in UNITS:
        raise ValueError("unit 不在白名单: %s" % unit)
    if unit not in TOGGLEABLE:
        raise ValueError("unit 不可开关: %s" % unit)
    with _toggle_lock:
        rc, so, se = run(["systemctl", action, unit], timeout=30)
        st = unit_status(unit)
    return {"unit": unit, "ok": rc == 0, "active": st["active"],
            "enabled": st["enabled"],
            "message": (so or se).strip() or ("rc=%d" % rc)}


def start_unit(unit):
    return _toggle(unit, "start")


def stop_unit(unit):
    return _toggle(unit, "stop")


def service_logs(unit, lines=100):
    if unit not in UNITS:
        raise ValueError("unit 不在白名单: %s" % unit)
    lines = max(10, min(int(lines), 300))
    if not _has("journalctl"):
        return []
    rc, so, se = run(["journalctl", "-u", unit, "-n", str(lines), "--no-pager", "-o", "short-iso"], timeout=10)
    text = so or se
    return [line for line in text.splitlines() if line.strip()][-lines:]


# ---------------- 队列 / spool ----------------
def queue_stats(db_path=None):
    cfg = load_config()
    storage = cfg.get("storage") or {}
    path = db_path or storage.get("db_path") or "/var/lib/gateway/queue.db"
    max_rows = int(storage.get("max_rows", 50000) or 50000)
    warn_percent = int(storage.get("queue_warn_percent", 80) or 80)
    out = {"path": path, "exists": os.path.exists(path), "rows": 0,
           "bytes": 0, "oldest_ts": None, "newest_ts": None,
           "max_rows": max_rows, "warn_percent": warn_percent,
           "percent": 0.0, "level": "ok", "spool": spool_stats()}
    if not os.path.exists(path):
        return out
    out["bytes"] = os.path.getsize(path)
    try:
        import sqlite3
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            cur = conn.execute("SELECT COUNT(*) FROM events")
            out["rows"] = int(cur.fetchone()[0])
            cur = conn.execute("SELECT MIN(ts), MAX(ts) FROM events")
            row = cur.fetchone()
            out["oldest_ts"], out["newest_ts"] = row[0], row[1]
        finally:
            conn.close()
    except Exception as exc:
        out["error"] = str(exc)
    out["percent"] = round(out["rows"] * 100.0 / max(1, max_rows), 1)
    out["level"] = "critical" if out["percent"] >= 95 else \
        "warn" if out["percent"] >= warn_percent else "ok"
    return out


def spool_stats():
    out = {"dir": SPOOL_DIR, "files": 0, "bytes": 0}
    if not os.path.isdir(SPOOL_DIR):
        return out
    for name in os.listdir(SPOOL_DIR):
        p = os.path.join(SPOOL_DIR, name)
        if os.path.isfile(p):
            out["files"] += 1
            out["bytes"] += os.path.getsize(p)
    return out


# ---------------- 网络只读 ----------------
def _ip_json(args):
    rc, so, se = run(["ip", "-j"] + args, timeout=5)
    if rc != 0:
        return None
    try:
        return json.loads(so)
    except ValueError:
        return None


def network_status():
    out = {"available": _has("ip"), "interfaces": [], "routes": [],
           "dns": [], "hostname": socket.gethostname()}
    for path in ("/etc/resolv.conf",):
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("nameserver "):
                        out["dns"].append(line.split()[1])
        except OSError:
            pass
    if not out["available"]:
        return out
    addrs = _ip_json(["addr"]) or []
    for item in addrs:
        iface = {"name": item.get("ifname"), "state": item.get("operstate", ""),
                 "mac": item.get("address", ""), "addresses": []}
        for info in item.get("addr_info", []):
            iface["addresses"].append("%s/%s" % (info.get("local"), info.get("prefixlen")))
        out["interfaces"].append(iface)
    routes = _ip_json(["route"]) or []
    for r in routes:
        if r.get("dst"):
            out["routes"].append({"dst": r.get("dst"), "dev": r.get("dev"),
                                  "gateway": r.get("gateway", "")})
    return out


# ---------------- VPN / 检测 ----------------
def vpn_status(cfg=None):
    cfg = cfg or load_config()
    snap = read_vpn_status(cfg)
    if snap is None:
        return {"state": "unknown", "sas": 0, "established": 0, "children": 0,
                "bytes_in": 0, "bytes_out": 0, "hint": "vpn.enabled=false 或状态命令不可用"}
    return snap


def vpn_catalog():
    try:
        from vpn_catalog import CATALOG
        return CATALOG
    except Exception:
        return {"note": "vpn_catalog 模块不可用", "profiles": []}


def _detect_flag(d, key, default=True):
    value = (d or {}).get(key, default)
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def detect_status(cfg=None):
    cfg = cfg or load_config()
    d = (cfg or {}).get("detect") or {}
    detect_enabled = _detect_flag(d, "enabled", True)
    camera_enabled = _detect_flag(d, "camera_enabled", True)
    source = str(d.get("source") or "image").lower()
    state = {}
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (IOError, OSError, ValueError):
        state = {}
    images = []
    out_dir = d.get("output_dir") or ""
    if out_dir and os.path.isdir(out_dir):
        for name in sorted(os.listdir(out_dir), reverse=True)[:20]:
            if os.path.splitext(name)[1].lower() in IMAGE_TYPES:
                p = os.path.join(out_dir, name)
                images.append({"name": name, "bytes": os.path.getsize(p),
                               "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(p)))})
    camera = read_camera_state()
    if source == "camera" and not camera_enabled:
        camera = {"ok": False, "error": "相机已关闭", "frame_ready": False,
                  "frame_url": "/api/detect/frame"}
    elif camera:
        camera["frame_ready"] = frame_fresh()
        camera["frame_url"] = "/api/detect/frame"
    else:
        camera = {"ok": False, "error": "尚未启动相机", "frame_ready": False,
                  "frame_url": "/api/detect/frame"}
    camera["detect_enabled"] = detect_enabled
    camera["camera_enabled"] = camera_enabled
    return {"config": d, "state": state, "recent_images": images, "camera": camera}


# ---------------- 主机/磁盘 ----------------
_prev_cpu = {}


def _meminfo(path="/proc/meminfo"):
    out = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                k, _, rest = line.partition(":")
                out[k] = int(rest.strip().split()[0])
    except (OSError, ValueError, IndexError):
        return {}
    total = out.get("MemTotal", 0) * 1024
    avail = out.get("MemAvailable", 0) * 1024
    used = max(0, total - avail)
    return {"total_bytes": total, "available_bytes": avail, "used_bytes": used,
            "used_percent": round(used * 100.0 / total, 1) if total else 0}


def _cpu_percent(path="/proc/stat"):
    """CPU 利用率：两次采样 /proc/stat 的差值；首次调用返回 None。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            line = f.readline()
    except OSError:
        return None
    parts = line.split()
    if not parts or parts[0] != "cpu":
        return None
    try:
        values = [int(v) for v in parts[1:8]]
    except ValueError:
        return None
    if len(values) < 5:
        return None
    idle = values[3] + values[4]
    total = sum(values)
    prev = _prev_cpu.get(path)
    _prev_cpu[path] = (idle, total)
    if not prev:
        return None
    d_idle = idle - prev[0]
    d_total = total - prev[1]
    if d_total <= 0 or d_idle < 0:
        return None
    pct = (d_total - d_idle) * 100.0 / d_total
    return round(max(0.0, min(100.0, pct)), 1)


def _temperature():
    for path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = int((f.read() or "0").strip())
            return round(raw / 1000.0, 1)
        except (OSError, ValueError):
            continue
    return None


def system_info():
    uptime = 0
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            uptime = int(float(f.read().split()[0]))
    except (OSError, ValueError):
        pass
    usage = None
    try:
        du = shutil.disk_usage("/")
        usage = {"total_bytes": du.total, "used_bytes": du.used, "free_bytes": du.free,
                 "used_percent": round(du.used * 100.0 / du.total, 1) if du.total else 0}
    except OSError:
        pass
    load = list(os.getloadavg()) if hasattr(os, "getloadavg") else []
    return {
        "hostname": socket.gethostname(),
        "platform": sys.platform,
        "kernel": os.uname().release if hasattr(os, "uname") else "",
        "machine": os.uname().machine if hasattr(os, "uname") else "",
        "python": sys.version.split()[0],
        "uptime_seconds": uptime,
        "memory": _meminfo(),
        "disk": usage,
        "temperature_c": _temperature(),
        "cpu_count": os.cpu_count(),
        "cpu": {"count": os.cpu_count(), "percent": _cpu_percent(), "loadavg": load},
        "loadavg": load,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def slave_connection(state):
    """从机连接状态：在线 / 未接入（未接入含从未接入和当前无数据）。"""
    if not isinstance(state, dict):
        return "unreachable"
    return "online" if state.get("online") else "unreachable"


def host_summary():
    """总览用的主机资源快照：少而稳定的字段，避免把整份 system_info 塞给 HMI。"""
    info = system_info()
    return {
        "hostname": info.get("hostname"),
        "kernel": info.get("kernel"),
        "uptime_seconds": info.get("uptime_seconds", 0),
        "cpu_count": info.get("cpu_count"),
        "cpu": info.get("cpu") or {"count": info.get("cpu_count"),
                                   "percent": None, "loadavg": info.get("loadavg") or []},
        "loadavg": info.get("loadavg") or [],
        "memory": info.get("memory") or {},
        "disk": info.get("disk") or {},
    }


# ---------------- 配置备份 ----------------
def backup_dir():
    return BACKUP_DIR


def list_config_backups():
    out = []
    if not os.path.isdir(BACKUP_DIR):
        return out
    for name in sorted(os.listdir(BACKUP_DIR), reverse=True):
        if not name.endswith(".yaml") and not name.endswith(".yml"):
            continue
        p = os.path.join(BACKUP_DIR, name)
        if not os.path.isfile(p):
            continue
        out.append({"file": name, "bytes": os.path.getsize(p),
                    "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(p)))})
    return out


def safe_backup_path(name):
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise ValueError("备份文件名非法")
    p = os.path.join(BACKUP_DIR, name)
    if os.path.realpath(os.path.dirname(p)) != os.path.realpath(BACKUP_DIR):
        raise ValueError("备份文件越界")
    if not os.path.isfile(p):
        raise ValueError("备份不存在: %s" % name)
    return p


# ---------------- MySQL 备份 ----------------
def db_backup(cfg=None, keep=BACKUP_KEEP):
    cfg = cfg or load_config()
    conf = load_db_config(cfg)
    if not conf.get("enabled") or not conf.get("password"):
        raise RuntimeError("数据库未启用或缺少口令")
    target_dir = "/var/backups/gateway"
    os.makedirs(target_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = os.path.join(target_dir, "mysql-gateway-%s.sql.gz" % stamp)
    env = dict(os.environ, MYSQL_PWD=conf["password"])
    cmd = ["mysqldump", "-h", str(conf["host"]), "-P", str(conf["port"]),
           "-u", str(conf["user"]), "--single-transaction", "--quick",
           "--databases", str(conf["name"])]
    if not _has("mysqldump"):
        raise RuntimeError("缺少 mysqldump（apt install mysql-client）")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    with gzip.open(target, "wb") as gz:
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            gz.write(chunk)
        proc.stdout.close()
        err = proc.stderr.read().decode("utf-8", "replace")
        proc.stderr.close()
        rc = proc.wait()
    if rc != 0:
        raise RuntimeError("mysqldump 失败: %s" % (err.strip()[:300] or ("rc=%d" % rc)))
    backups = sorted(glob.glob(os.path.join(target_dir, "mysql-gateway-*.sql.gz")))
    for old in backups[:-keep]:
        try:
            os.remove(old)
        except OSError:
            pass
    return {"file": target, "bytes": os.path.getsize(target), "keep": keep}


# ---------------- 系统写操作 ----------------
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def set_hostname(name):
    name = (name or "").strip()
    if not _HOST_RE.match(name):
        raise ValueError("主机名非法（字母数字与 -，最长 63）")
    if not _has("hostnamectl"):
        raise RuntimeError("hostnamectl 不可用")
    rc, so, se = run(["hostnamectl", "set-hostname", name], timeout=10)
    if rc != 0:
        raise RuntimeError((se or so).strip() or "hostnamectl 失败")
    return {"hostname": name}


def set_timezone(tz):
    tz = (tz or "").strip()
    if not re.match(r"^[A-Za-z0-9_+\-/]+$", tz) or ".." in tz:
        raise ValueError("时区名非法")
    if not os.path.exists(os.path.join("/usr/share/zoneinfo", tz)):
        raise ValueError("时区不存在: %s" % tz)
    if not _has("timedatectl"):
        raise RuntimeError("timedatectl 不可用")
    rc, so, se = run(["timedatectl", "set-timezone", tz], timeout=10)
    if rc != 0:
        raise RuntimeError((se or so).strip() or "timedatectl 失败")
    return {"timezone": tz}


def set_ntp(enabled, servers=None):
    if not _has("timedatectl"):
        raise RuntimeError("timedatectl 不可用")
    servers = [s.strip() for s in (servers or []) if s.strip()]
    for s in servers:
        if not re.match(r"^[A-Za-z0-9_.:\-]+$", s):
            raise ValueError("NTP 服务器非法: %s" % s)
    if servers:
        conf = "/etc/systemd/timesyncd.conf"
        try:
            os.makedirs(os.path.dirname(conf), exist_ok=True)
            with open(conf, "w", encoding="utf-8") as f:
                f.write("[Time]\nNTP=%s\n" % " ".join(servers))
            run(["systemctl", "restart", "systemd-timesyncd"], timeout=15)
        except OSError as exc:
            raise RuntimeError("写 timesyncd.conf 失败: %s" % exc)
    rc, so, se = run(["timedatectl", "set-ntp", "true" if enabled else "false"], timeout=10)
    if rc != 0:
        raise RuntimeError((se or so).strip() or "timedatectl set-ntp 失败")
    return {"ntp": bool(enabled), "servers": servers}


def request_reboot(delay=1.0):
    """延迟 1s 再重启, 让 HTTP 响应先发出去。"""
    import threading

    def _do():
        time.sleep(max(0.2, float(delay)))
        run(["systemctl", "reboot"], timeout=10)

    threading.Thread(target=_do, daemon=True).start()
    return {"reboot": "scheduled"}
