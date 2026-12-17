#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gateway-health —— 主动健康巡检（三级告警的来源之一）

与 control_service 的区别:
- control 只看从机寄存器（温度/压力/NG），发现的是「工艺异常」；
- health 看的是「网关自身能不能干活」：关键服务死没死、MQTT 通不通、
  从机在线/数据是否还在更新、上传队列积压多少。

告警分级（common.severity_int 的 1/2/3）:
- 3 高（红）: 影响基本业务 —— 关键服务不在、MQTT 断、从机离线
- 2 中（黄）: 影响部分功能 —— 从机数据超时/采集报错
- 1 低（蓝）: 不直接影响业务 —— 上传队列积压

去重: 检查结果按 key 存 /var/lib/gateway/health-state.json，
只有「新出现」或「等级变化」才写 MySQL alerts，避免每 30 秒刷屏。
"""
import glob
import json
import os
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import time

sys.path.insert(0, "/opt/gateway")
from common import BACKUP_DIR, load_config, get_logger, read_state, write_state
from notifier import Notifier, build_event

try:
    from dbwriter import DBWriter
except ImportError:  # 单测/宿主静态检查
    DBWriter = None

log = get_logger("health")

STATE_FILE = os.environ.get("GATEWAY_HEALTH_STATE") or "/var/lib/gateway/health-state.json"
DEFAULT_INTERVAL = 30
DEFAULT_STALE_SECONDS = 90
DEFAULT_QUEUE_WARN_ROWS = 5000
CRITICAL_UNITS = ("gateway-web", "gateway-control", "gateway-uplink", "mysql")
SEVERITY_LABELS = {1: "低", 2: "中", 3: "高"}


# ---------------------------------------------------------------- 单项检查
def unit_state(unit, run=subprocess.run):
    """systemctl is-active 的薄封装；没有 systemctl（如宿主开发机）返回 unknown。"""
    try:
        proc = run(["systemctl", "is-active", unit], capture_output=True,
                   text=True, timeout=3)
    except Exception:
        return "unknown"
    text = (proc.stdout or "").strip().splitlines()
    return text[0] if text else "unknown"


def mqtt_reachable(host, port, timeout=2.0, connect=socket.create_connection):
    if not host:
        return None
    try:
        sock = connect((host, int(port)), timeout=timeout)
        sock.close()
        return True
    except Exception:
        return False


def queue_rows(db_path):
    """读 SQLite 队列行数；库还没建时不报错（服务尚未采集）。"""
    if not db_path or not os.path.exists(db_path):
        return 0
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=3)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        finally:
            conn.close()
    except Exception:
        return 0


def queue_oldest(db_path):
    """返回队列最早一条事件的 epoch 秒；空队列/库不存在返回 None。"""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=3)
        try:
            row = conn.execute("SELECT MIN(ts) FROM events").fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            return None
        return time.mktime(time.strptime(str(row[0])[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return None


def cert_expiry_days(path, now=None):
    if not path or not os.path.isfile(path):
        return None
    now = time.time() if now is None else now
    try:
        info = ssl._ssl._test_decode_cert(path)
        return round((ssl.cert_time_to_seconds(info["notAfter"]) - now) / 86400.0, 1)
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
        return round((ssl.cert_time_to_seconds(text.split(marker, 1)[1].strip()) - now)
                     / 86400.0, 1)
    except Exception:
        return None


def backup_age_seconds(dir_path=None, now=None):
    root = dir_path or BACKUP_DIR
    now = time.time() if now is None else now
    files = glob.glob(os.path.join(root, "bundle-*.tar.gz"))
    if not files:
        return None
    try:
        return max(0, int(now - os.path.getmtime(max(files, key=os.path.getmtime))))
    except OSError:
        return None


def resource_snapshot(cfg, now=None):
    """采集健康阈值所需的资源事实；失败字段为 None，不抛异常。"""
    now = time.time() if now is None else now
    storage = cfg.get("storage") or {}
    web = ((cfg.get("security") or {}).get("web") or {})
    mqtt = cfg.get("mqtt") or {}
    try:
        disk = shutil.disk_usage("/")
        disk_free = round(disk.free * 100.0 / disk.total, 1) if disk.total else None
    except OSError:
        disk_free = None
    oldest = queue_oldest(storage.get("db_path"))
    certs = {}
    for name, path in (("web", web.get("cert") or "/etc/gateway/tls/web.crt"),
                       ("mqtt_server", mqtt.get("tls_cert") or ""),
                       ("mqtt_client", mqtt.get("client_cert") or "")):
        days = cert_expiry_days(path, now=now)
        if days is not None:
            certs[name] = days
    return {
        "queue_oldest_age": max(0, int(now - oldest)) if oldest is not None else None,
        "disk_free_percent": disk_free,
        "certs": certs,
        "backup_age_seconds": backup_age_seconds(now=now),
    }


def resource_checks(cfg, resources, now=None):
    """纯函数：队列老化/磁盘/证书/备份过期检查。"""
    health = cfg.get("health") or {}
    res = resources or {}
    checks = []
    age = res.get("queue_oldest_age")
    limit = int(health.get("queue_age_warn_seconds") or 300)
    if age is not None and age > limit:
        checks.append({"key": "queue:age", "severity": 1,
                       "message": "队列最早事件已等待 %d 秒（阈值 %d）" % (age, limit)})
    free = res.get("disk_free_percent")
    limit = float(health.get("disk_free_percent") or 10)
    if free is not None and free < limit:
        checks.append({"key": "disk:free", "severity": 2,
                       "message": "根分区剩余 %.1f%%（阈值 %.1f%%）" % (free, limit)})
    limit = float(health.get("cert_warn_days") or 30)
    for name, days in sorted((res.get("certs") or {}).items()):
        if days < limit:
            checks.append({"key": "cert:%s:expiry" % name, "severity": 2,
                           "message": "证书 %s 剩余 %.0f 天（阈值 %.0f）" % (name, days, limit)})
    age = res.get("backup_age_seconds")
    limit = float(health.get("backup_warn_hours") or 36) * 3600
    if age is not None and age > limit:
        checks.append({"key": "backup:age", "severity": 1,
                       "message": "最近全量备份已 %.1f 小时（阈值 %.0f）"
                                  % (age / 3600.0, limit / 3600.0)})
    return checks


def slave_checks(state, stale_seconds=DEFAULT_STALE_SECONDS, now=None):
    """从 control 写的 state.json 里提炼从机健康项。"""
    checks = []
    now = time.time() if now is None else now
    slaves = state.get("slaves") if isinstance(state, dict) else None
    if not isinstance(slaves, dict):
        slaves = {}
        if state.get("online") is not None:      # 单从机兼容结构
            slaves = {state.get("slave_id") or "slave-1": state}
    for sid, item in slaves.items():
        if not isinstance(item, dict):
            continue
        name = item.get("name") or sid
        if item.get("online") is False:
            checks.append({"key": "slave:%s:offline" % sid, "severity": 3,
                           "message": "从机 %s 离线" % name})
            continue
        last_ts = item.get("last_ts") or item.get("ts")
        if last_ts:
            try:
                ts = time.mktime(time.strptime(str(last_ts)[:19], "%Y-%m-%dT%H:%M:%S"))
            except Exception:
                ts = None
            if ts is not None and now - ts > stale_seconds:
                checks.append({"key": "slave:%s:stale" % sid, "severity": 2,
                               "message": "从机 %s 数据已 %.0f 秒未更新" % (name, now - ts)})
        if item.get("error"):
            checks.append({"key": "slave:%s:error" % sid, "severity": 2,
                           "message": "从机 %s 采集异常: %s" % (name, item.get("error"))})
    return checks


def evaluate(cfg, state, units, mqtt_ok, rows, now=None, resources=None):
    """纯函数：输入现状，输出当前所有健康检查项（不写任何东西，便于单测）。"""
    health = cfg.get("health") or {}
    critical = health.get("critical_units") or CRITICAL_UNITS
    checks = []
    for unit in critical:
        text = (units or {}).get(unit, "unknown")
        if text == "unknown":
            continue
        if text != "active":
            checks.append({"key": "unit:%s" % unit, "severity": 3,
                           "message": "关键服务 %s 未运行（%s）" % (unit, text)})

    if mqtt_ok is False:
        m = cfg.get("mqtt") or {}
        checks.append({"key": "mqtt", "severity": 3,
                       "message": "MQTT Broker %s:%s 不可达" % (m.get("host"), m.get("port"))})

    stale = int(health.get("stale_seconds") or DEFAULT_STALE_SECONDS)
    checks.extend(slave_checks(state, stale, now=now))

    storage = cfg.get("storage") or {}
    warn_rows = int(health.get("queue_warn_rows") or 0)
    if not warn_rows:
        max_rows = int(storage.get("max_rows", 50000) or 50000)
        percent = int(storage.get("queue_warn_percent", 80) or 80)
        warn_rows = max(1, int(max_rows * percent / 100.0))
    if rows >= warn_rows:
        checks.append({"key": "queue", "severity": 1,
                       "message": "上传队列积压 %d 条（阈值 %d）" % (rows, warn_rows)})
    if resources:
        checks.extend(resource_checks(cfg, resources, now=now))
    return checks


# ---------------------------------------------------------------- 去重与落库
def diff_checks(previous, current, report_recovery=True):
    """返回 (events, snapshot)。

    events: [{key, severity, message, recovered}]，只有新出现/等级变化才产生；
    snapshot: 本次结果（写回 state 文件，下次比较用）。
    """
    previous = previous or {}
    events = []
    snapshot = {}
    for item in current:
        key = item["key"]
        snapshot[key] = {"severity": int(item["severity"]), "message": item["message"]}
        old = previous.get(key)
        if not old:
            events.append(dict(item, recovered=False))
        elif int(old.get("severity", 0)) != int(item["severity"]):
            events.append(dict(item, recovered=False))
    if report_recovery:
        for key, old in previous.items():
            if key not in snapshot:
                events.append({"key": key, "severity": 1,
                               "message": "已恢复：%s" % (old.get("message") or key),
                               "recovered": True})
    return events, snapshot


def submit_alerts(writer, events, device_id=""):
    if writer is None:
        return 0
    sent = 0
    for item in events:
        sev = int(item["severity"])
        writer.submit("alert", {
            "slave_id": "gateway",
            "rule_name": "健康巡检",
            "level": 1,
            "severity": sev,
            "message": "[%s] %s" % (SEVERITY_LABELS.get(sev, sev), item["message"]),
            "value": 0,
        })
        sent += 1
    return sent


_health_notifier = None


def _notify_events(cfg, events):
    """把健康巡检事件外发到与 control 相同的报警 webhook；失败不影响巡检。"""
    global _health_notifier
    url = str((((cfg or {}).get("security") or {}).get("alert") or {})
              .get("webhook_url") or "").strip()
    if not url or not events:
        return
    try:
        if _health_notifier is None or getattr(_health_notifier, "url", "") != url:
            _health_notifier = Notifier(cfg)
        for item in events:
            _health_notifier.notify(build_event({
                "severity": int(item.get("severity", 1)),
                "message": item.get("message") or item.get("key"),
                "recovered": bool(item.get("recovered")),
                "source": "health",
            }, kind="health"))
    except Exception as exc:
        log.warning("健康告警外发入队失败: %s", exc)


def _load_prev(path):
    data = read_state(path)
    if not isinstance(data, dict):
        return {}, {}
    meta = {k: v for k, v in data.items() if k != "checks"}
    return data.get("checks") or {}, meta


def run_once(cfg=None, writer=None, state_path=None, run=subprocess.run,
             connect=socket.create_connection, now=None):
    """执行一轮巡检；返回写入的告警条数（--once 与单测用）。"""
    cfg = cfg or load_config()
    state_path = state_path or STATE_FILE
    health = cfg.get("health") or {}
    units = {u: unit_state(u, run=run) for u in (health.get("critical_units") or CRITICAL_UNITS)}
    mqtt = cfg.get("mqtt") or {}
    mqtt_ok = mqtt_reachable(mqtt.get("host"), mqtt.get("port", 1883), connect=connect)
    state = read_state(os.environ.get("GATEWAY_STATE_PATH") or "/var/lib/gateway/state.json")
    rows = queue_rows((cfg.get("storage") or {}).get("db_path"))
    resources = resource_snapshot(cfg, now=now)
    current = evaluate(cfg, state, units, mqtt_ok, rows, now=now, resources=resources)

    prev, meta = _load_prev(state_path)
    events, snapshot = diff_checks(prev, current,
                                   report_recovery=bool(health.get("report_recovery", True)))
    if events:
        if writer is None and DBWriter is not None:
            writer = DBWriter()
        submit_alerts(writer, events, (cfg.get("gateway") or {}).get("device_id", ""))
        _notify_events(cfg, events)
        log.info("健康巡检: %d 项变化 %s", len(events),
                 ", ".join(e["message"] for e in events))
    meta["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    meta["checks"] = snapshot
    try:
        write_state(meta, state_path)
    except Exception as exc:
        log.warning("health-state 写入失败: %s", exc)
    return len(events)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="gateway health monitor")
    parser.add_argument("--once", action="store_true", help="只跑一轮，便于验收")
    parser.add_argument("--config", default=os.environ.get("GATEWAY_CONFIG"))
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    if args.once:
        n = run_once(cfg)
        print("HEALTH_ONCE checks_emitted=%d" % n)
        return 0
    health = cfg.get("health") or {}
    interval = float(os.environ.get("GATEWAY_HEALTH_INTERVAL") or
                     health.get("interval") or DEFAULT_INTERVAL)
    log.info("健康巡检启动: 周期 %.0fs, 关键服务 %s", interval,
             health.get("critical_units") or list(CRITICAL_UNITS))
    while True:
        try:
            run_once(cfg)
        except Exception as exc:          # 巡检自身不能把服务带崩
            log.warning("巡检失败: %s", exc)
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main())
