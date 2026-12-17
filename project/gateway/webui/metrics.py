#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行指标采集与 Prometheus 文本导出。

设计约束:
- 只读；不写数据库、不阻塞采集主循环。
- 采集失败降级为 0/空，不让 /metrics 整体 500。
- 证书过期时间优先用 ssl 解码，失败时回退 openssl；两者都失败则跳过。
"""
import glob
import os
import shutil
import ssl
import subprocess
import time

from common import BACKUP_DIR, STATE_PATH, app_version, read_state
try:
    from . import services as S
except ImportError:  # app.py 以脚本方式启动时没有包上下文
    import services as S

VERSION = app_version()
METRICS_PREFIX = "gateway_"


def _safe_float(value, default=0.0):
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        return default


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_ts(value):
    if not value:
        return None
    try:
        return time.mktime(time.strptime(str(value)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, OverflowError):
        return None


def cert_expires_in_days(path, now=None):
    """返回证书剩余天数；文件不存在/解析失败返回 None。"""
    if not path or not os.path.isfile(path):
        return None
    now = time.time() if now is None else now
    try:
        info = ssl._ssl._test_decode_cert(path)
        ts = ssl.cert_time_to_seconds(info.get("notAfter", ""))
        return round((ts - now) / 86400.0, 1)
    except Exception:
        pass
    try:
        proc = subprocess.run(["openssl", "x509", "-enddate", "-noout", "-in", path],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=3, check=False)
        text = (proc.stdout or b"").decode("utf-8", "replace")
        marker = "notAfter="
        if marker not in text:
            return None
        ts = ssl.cert_time_to_seconds(text.split(marker, 1)[1].strip())
        return round((ts - now) / 86400.0, 1)
    except Exception:
        return None


def backup_info(dir_path=None, now=None):
    """最近全量备份与数量；目录不可读时返回 0/None。"""
    now = time.time() if now is None else now
    root = dir_path or BACKUP_DIR
    files = sorted(glob.glob(os.path.join(root, "bundle-*.tar.gz")))
    if not files:
        return {"count": 0, "last_age_seconds": None, "last_file": ""}
    try:
        newest = max(files, key=os.path.getmtime)
        age = max(0, int(now - os.path.getmtime(newest)))
    except OSError:
        return {"count": len(files), "last_age_seconds": None, "last_file": ""}
    return {"count": len(files), "last_age_seconds": age, "last_file": newest}


def _slave_counts(state):
    slaves = (state or {}).get("slaves") if isinstance(state, dict) else None
    if not isinstance(slaves, dict):
        if isinstance(state, dict) and state.get("online") is not None:
            slaves = {state.get("slave_id") or "slave-1": state}
        else:
            slaves = {}
    total = len(slaves)
    online = sum(1 for item in slaves.values()
                 if isinstance(item, dict) and item.get("online"))
    return {"total": total, "online": online}


def _alert_counts(db):
    out = {"total": 0, "high": 0, "medium": 0, "low": 0}
    if db is None or not getattr(db, "enabled", False):
        return out
    try:
        rows = db.query("SELECT severity, COUNT(*) AS n FROM alerts "
                        "WHERE acknowledged_at IS NULL AND cleared_at IS NULL "
                        "GROUP BY severity")
    except Exception:
        return out
    for row in rows or []:
        n = _safe_int((row or {}).get("n"))
        sev = _safe_int((row or {}).get("severity"), 2)
        out["total"] += n
        if sev >= 3:
            out["high"] += n
        elif sev == 2:
            out["medium"] += n
        else:
            out["low"] += n
    return out


def _cert_rows(cfg, now):
    mqtt = (cfg or {}).get("mqtt") or {}
    web = ((cfg or {}).get("security") or {}).get("web") or {}
    rows = []
    candidates = [
        ("web", web.get("cert") or "/etc/gateway/tls/web.crt"),
        ("mqtt_server", mqtt.get("tls_cert") or ""),
        ("mqtt_client", mqtt.get("client_cert") or ""),
    ]
    seen = set()
    for name, path in candidates:
        if not path or path in seen:
            continue
        seen.add(path)
        days = cert_expires_in_days(path, now=now)
        if days is not None:
            rows.append({"name": name, "path": path, "expires_in_days": days})
    return rows


def collect(cfg, db=None, now=None, system=None, queue=None, units=None,
            state=None, backups=None):
    """采集一份指标快照；依赖可注入，便于单测。"""
    now = time.time() if now is None else now
    sysinfo = S.system_info() if system is None else system
    q = S.queue_stats() if queue is None else queue
    unit_rows = S.services_status() if units is None else units
    st = read_state(STATE_PATH) if state is None else state
    b = backup_info(now=now) if backups is None else backups

    mem = (sysinfo or {}).get("memory") or {}
    disk = (sysinfo or {}).get("disk") or {}
    cpu = (sysinfo or {}).get("cpu") or {}
    oldest = _parse_ts((q or {}).get("oldest_ts"))
    queue_age = max(0, int(now - oldest)) if oldest is not None else None
    return {
        "ok": True,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
        "version": VERSION,
        "hostname": (sysinfo or {}).get("hostname") or "",
        "uptime_seconds": _safe_int((sysinfo or {}).get("uptime_seconds")),
        "cpu_percent": _safe_float((cpu or {}).get("percent")),
        "memory": {
            "total_bytes": _safe_int(mem.get("total_bytes")),
            "used_bytes": _safe_int(mem.get("used_bytes")),
            "percent": _safe_float(mem.get("used_percent")),
        },
        "disk": {
            "total_bytes": _safe_int(disk.get("total_bytes")),
            "free_bytes": _safe_int(disk.get("free_bytes")),
            "used_percent": _safe_float(disk.get("used_percent")),
        },
        "queue": {
            "rows": _safe_int((q or {}).get("rows")),
            "oldest_age_seconds": queue_age,
            "bytes": _safe_int((q or {}).get("bytes")),
            "spool_bytes": _safe_int(((q or {}).get("spool") or {}).get("bytes")),
            "percent": _safe_float((q or {}).get("percent")),
            "level": (q or {}).get("level") or "ok",
        },
        "slaves": _slave_counts(st),
        "alerts": _alert_counts(db),
        "units": [{"unit": u.get("unit"), "active": u.get("active") or "unknown"}
                  for u in (unit_rows or []) if isinstance(u, dict)],
        "certs": _cert_rows(cfg, now),
        "backups": b,
    }


def _esc_label(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _num(value):
    if value is None:
        return "0"
    if isinstance(value, bool):
        return "1" if value else "0"
    try:
        return str(float(value)) if isinstance(value, float) else str(int(value))
    except (TypeError, ValueError):
        return "0"


def prometheus(data):
    """把 collect() 快照渲染成 Prometheus text format 0.0.4。"""
    data = data or {}
    mem = data.get("memory") or {}
    disk = data.get("disk") or {}
    queue = data.get("queue") or {}
    slaves = data.get("slaves") or {}
    alerts = data.get("alerts") or {}
    lines = []
    declared = set()

    def add(name, value, labels=None, help_text=""):
        labels = labels or {}
        if help_text and name not in declared:
            declared.add(name)
            lines.append("# HELP %s%s %s" % (METRICS_PREFIX, name, help_text))
            lines.append("# TYPE %s%s gauge" % (METRICS_PREFIX, name))
        suffix = ""
        if labels:
            suffix = "{" + ",".join('%s="%s"' % (k, _esc_label(v))
                                    for k, v in sorted(labels.items())) + "}"
        lines.append("%s%s%s %s" % (METRICS_PREFIX, name, suffix, _num(value)))

    add("info", 1, {"version": data.get("version") or VERSION,
                    "hostname": data.get("hostname") or ""},
        "Gateway build and host identity.")
    add("uptime_seconds", data.get("uptime_seconds"), help_text="Gateway process host uptime.")
    add("cpu_percent", data.get("cpu_percent"), help_text="Host CPU utilisation percent.")
    add("memory_total_bytes", mem.get("total_bytes"), help_text="Host memory total bytes.")
    add("memory_used_bytes", mem.get("used_bytes"), help_text="Host memory used bytes.")
    add("memory_used_percent", mem.get("percent"), help_text="Host memory used percent.")
    add("disk_total_bytes", disk.get("total_bytes"), help_text="Root filesystem total bytes.")
    add("disk_free_bytes", disk.get("free_bytes"), help_text="Root filesystem free bytes.")
    add("disk_used_percent", disk.get("used_percent"), help_text="Root filesystem used percent.")
    add("queue_rows", queue.get("rows"), help_text="Rows waiting in the local uplink queue.")
    add("queue_oldest_seconds", queue.get("oldest_age_seconds"),
        help_text="Age of the oldest queued uplink row.")
    add("queue_spool_bytes", queue.get("spool_bytes"), help_text="Spool directory bytes.")
    add("queue_percent", queue.get("percent"), help_text="Queue high-watermark percent.")
    add("slaves_online", slaves.get("online"), help_text="Modbus slaves currently online.")
    add("slaves_total", slaves.get("total"), help_text="Configured Modbus slaves.")
    for sev in ("high", "medium", "low"):
        add("alerts_active", alerts.get(sev), {"severity": sev},
            help_text="Unacknowledged active alerts by severity.")
    for unit in data.get("units") or []:
        add("unit_active", 1 if unit.get("active") == "active" else 0,
            {"unit": unit.get("unit") or ""}, help_text="Systemd unit active state.")
    for cert in data.get("certs") or []:
        add("cert_expiry_seconds", float(cert.get("expires_in_days") or 0) * 86400.0,
            {"name": cert.get("name") or ""}, help_text="Certificate expiry in seconds.")
    add("last_backup_age_seconds", (data.get("backups") or {}).get("last_age_seconds"),
        help_text="Age of the newest full backup bundle.")
    return "\n".join(lines) + "\n"


def summary(data):
    """诊断页使用的精简摘要，避免把全部 unit/证书塞进页面。"""
    data = data or {}
    return {
        "version": data.get("version"),
        "cpu_percent": data.get("cpu_percent"),
        "memory_percent": (data.get("memory") or {}).get("percent"),
        "disk_used_percent": (data.get("disk") or {}).get("used_percent"),
        "queue_rows": (data.get("queue") or {}).get("rows"),
        "queue_oldest_age_seconds": (data.get("queue") or {}).get("oldest_age_seconds"),
        "slaves_online": (data.get("slaves") or {}).get("online"),
        "slaves_total": (data.get("slaves") or {}).get("total"),
        "alerts_active": (data.get("alerts") or {}).get("total"),
        "backup_age_seconds": (data.get("backups") or {}).get("last_age_seconds"),
        "certs": data.get("certs") or [],
        "ts": data.get("ts"),
    }
