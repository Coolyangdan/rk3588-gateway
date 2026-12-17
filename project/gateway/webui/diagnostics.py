#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""远程诊断：汇总检查、从机只读探测、脱敏导出。

原则：
- 只读。探测从机不写寄存器，不切控制输出；
- 所有导出内容先脱敏，日志里的口令/令牌/密钥行直接丢弃；
- 不依赖 Web 请求对象，宿主测试可注入 runner / client_factory。
"""
import datetime
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import time

import modbus_map as MM
from common import app_version, read_state

try:  # 作为包导入
    from . import services as S
    from .config_schema import mask_secrets
except ImportError:  # 作为脚本运行
    import services as S
    from config_schema import mask_secrets

VERSION = app_version()
CERT_PATHS = {
    "web": ("/etc/gateway/tls/web.crt", "Web HTTPS"),
    "vpn": ("/etc/swanctl/x509/gateway.pem", "IPsec 本端证书"),
}
_SECRET_LINE = re.compile(
    r"(password|passwd|token|secret|aka[_-]?k|aka[_-]?opc|private\s*key)",
    re.IGNORECASE)


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _num(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _ping_target_ok(target):
    """只允许 IPv4 字面量或合法主机名（拒绝 IPv6、参数注入与空白）。"""
    if not target or len(target) > 253 or any(ch.isspace() for ch in target):
        return False
    try:
        return ipaddress.ip_address(target).version == 4
    except ValueError:
        pass
    if re.search(r"[^A-Za-z0-9.-]", target):
        return False
    return all(_HOST_LABEL_RE.match(label) for label in target.split("."))


def _parse_ping_output(text):
    text = text or ""
    out = {"address": None, "sent": 0, "received": 0, "packet_loss": None,
           "min_ms": None, "avg_ms": None, "max_ms": None, "replies": []}
    head = re.search(r"PING\s+\S+\s+\(([^)]+)\)", text)
    if head:
        out["address"] = head.group(1)
    summary = re.search(
        r"(\d+)\s+packets transmitted,\s*(\d+)\s+(?:packets\s+)?received,\s*([\d.]+)%\s+packet loss",
        text)
    if summary:
        out["sent"] = int(summary.group(1))
        out["received"] = int(summary.group(2))
        out["packet_loss"] = float(summary.group(3))
    stats = re.search(
        r"(?:rtt|round-trip)\s+min/avg/max(?:/mdev)?\s*=\s*"
        r"([\d.]+)/([\d.]+)/([\d.]+)", text)
    if stats:
        out["min_ms"] = float(stats.group(1))
        out["avg_ms"] = float(stats.group(2))
        out["max_ms"] = float(stats.group(3))
    reply_re = re.compile(
        r"from\s+([0-9A-Fa-f:.]+):\s+icmp_seq=(\d+)\s+ttl=(\d+)\s+time[=<]([\d.]+)\s*ms")
    for m in reply_re.finditer(text):
        out["replies"].append({
            "seq": int(m.group(2)),
            "from": m.group(1),
            "ttl": int(m.group(3)),
            "time_ms": float(m.group(4)),
        })
    return out


def _ping_error_text(stdout, stderr, rc):
    for raw in ((stderr or "") + "\n" + (stdout or "")).splitlines():
        line = raw.strip()
        if not line:
            continue
        if (line.startswith("PING ") or line.startswith("---")
                or "packets transmitted" in line
                or line.startswith("rtt ") or line.startswith("round-trip ")
                or "bytes from" in line or "icmp_seq=" in line):
            continue
        return line[:200]
    return "Ping 失败（退出码 %s）" % rc


def ping_host(target, runner=None, timeout=10.0):
    """执行固定 4 个 ICMP 包，返回可读统计；不经过 shell，不抛网络异常。"""
    target = (target or "").strip()
    if not _ping_target_ok(target):
        raise ValueError("目标需为 IPv4 地址或主机名（不支持 IPv6）")
    # 仅用 -c 4 -W 2：iputils 的 -w deadline 到达期限前会持续补发，实测会变成 8 包
    cmd = ["ping", "-n", "-c", "4", "-W", "2", target]
    env = dict(os.environ, LC_ALL="C", LANG="C")
    if runner is None:
        runner = subprocess.run
    result = {"target": target, "address": None, "ok": False, "sent": 0,
              "received": 0, "packet_loss": None, "min_ms": None,
              "avg_ms": None, "max_ms": None, "replies": [], "error": None}
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        stdout = getattr(proc, "stdout", "") or ""
        stderr = getattr(proc, "stderr", "") or ""
        rc = getattr(proc, "returncode", 1)
        result.update(_parse_ping_output(stdout))
        if rc == 0 and result["received"] > 0:
            result["ok"] = True
        elif rc == 0 and result["received"] == 0:
            result["error"] = "未收到任何回复"
        else:
            err = _ping_error_text(stdout, stderr, rc)
            if (err == "Ping 失败（退出码 %s）" % rc
                    and result["received"] == 0 and result["packet_loss"] == 100.0):
                err = "未收到任何回复（100% 丢包）"
            result["error"] = err
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", "replace")
        result.update(_parse_ping_output(partial))
        result["error"] = "Ping 超时"
    except Exception as exc:
        result["error"] = ("无法执行 ping: %s" % exc)[:200]
    return result


def _slave_defs(cfg):
    modbus = (cfg or {}).get("modbus") or {}
    base_regs = modbus.get("regs") or {}
    rows = modbus.get("slaves")
    out = []
    if isinstance(rows, list) and rows:
        for i, raw in enumerate(rows):
            item = dict(raw or {})
            sid = str(item.get("id") or "slave-%d" % (i + 1))
            regs = dict(base_regs)
            regs.update(item.get("regs") or {})
            out.append({
                "id": sid,
                "name": item.get("name") or sid,
                "mode": str(item.get("mode") or modbus.get("mode", "tcp")).lower(),
                "host": item.get("host") or modbus.get("host"),
                "port": _num(item.get("port") or modbus.get("port", 502), 502),
                "device": item.get("device") or modbus.get("device"),
                "baudrate": _num(item.get("baudrate") or modbus.get("baudrate", 9600), 9600),
                "unit_id": _num(item.get("unit_id", 1), 1),
                "regs": regs,
                "enabled": bool(item.get("enabled", True)),
            })
    if not out:
        out.append({
            "id": "slave-1", "name": "主从机",
            "mode": str(modbus.get("mode", "tcp")).lower(),
            "host": modbus.get("host"), "port": _num(modbus.get("port", 502), 502),
            "device": modbus.get("device"),
            "baudrate": _num(modbus.get("baudrate", 9600), 9600),
            "unit_id": _num(modbus.get("unit_id", 1), 1),
            "regs": base_regs, "enabled": True,
        })
    return out


def _runtime(cfg=None):
    st = read_state() or {}
    st = _sanitize(st) if isinstance(st, dict) else {}
    by_id = st.get("slaves") if isinstance(st.get("slaves"), dict) else {}
    out = []
    for item in _slave_defs(cfg or {}):
        rt = by_id.get(item["id"]) if isinstance(by_id.get(item["id"]), dict) else {}
        if not rt and item["id"] == "slave-1" and "temperature" in st:
            rt = st
        out.append(dict(item, **{
            "online": bool(rt.get("online")),
            "last_ts": rt.get("last_ts") or rt.get("ts"),
            "temperature": rt.get("temperature"),
            "pressure": rt.get("pressure"),
            "error": rt.get("error"),
        }))
    return out


def _check(key, ok, severity, message, **extra):
    row = {"key": key, "ok": bool(ok), "severity": int(severity),
           "message": message}
    row.update(extra)
    return row


def _tcp_ok(host, port, timeout=2.0):
    if not host:
        return False, "未配置 host"
    try:
        with socket.create_connection((str(host), int(port)), timeout=timeout):
            return True, "TCP %s:%s 可达" % (host, port)
    except Exception as exc:
        return False, "TCP %s:%s 不可达: %s" % (host, port, exc)


def _cert_days(path):
    if not path or not os.path.isfile(path):
        return None, "文件不存在"
    try:
        data = ssl._ssl._test_decode_cert(path)
        raw = data.get("notAfter")
        end = ssl.cert_time_to_seconds(raw) if raw else 0
        days = int((end - time.time()) // 86400)
        return days, "到期 %s" % raw
    except Exception as exc:
        return None, "证书解析失败: %s" % exc


def checks(cfg, runner=None):
    """返回诊断检查列表；runner 可注入（宿主测试/无 systemctl 环境）。"""
    cfg = cfg or {}
    out = []
    out.append(_check("config", True, 1, "配置可解析"))
    # 服务
    try:
        units = {u.get("unit"): u.get("active") for u in S.services_status()}
    except Exception as exc:
        units = {}
        out.append(_check("services", False, 2, "服务状态读取失败: %s" % exc))
    critical = ("gateway-web", "gateway-control", "gateway-uplink")
    for unit in S.UNITS:
        state = units.get(unit) or "unknown"
        if state == "unknown":
            continue
        ok = state == "active"
        out.append(_check("unit:%s" % unit, ok,
                          3 if unit in critical else 2,
                          "%s %s" % (unit, state), unit=unit, state=state))
    # 数据库
    try:
        from db import get_database
        db = get_database(cfg)
        if not db.enabled:
            out.append(_check("database", True, 1, "数据库未启用（历史/账号不可用）"))
        else:
            ok, detail = db.healthy()
            out.append(_check("database", ok, 3 if not ok else 1,
                              "MySQL: %s" % detail))
    except Exception as exc:
        out.append(_check("database", False, 2, "数据库检查失败: %s" % exc))
    # MQTT broker
    mqtt = cfg.get("mqtt") or {}
    if mqtt.get("host"):
        ok, msg = _tcp_ok(mqtt.get("host"), mqtt.get("port", 1883))
        out.append(_check("mqtt", ok, 2, msg))
    # 队列
    try:
        q = S.queue_stats()
        if q.get("error"):
            out.append(_check("queue", False, 2, "队列读取失败: %s" % q["error"]))
        else:
            out.append(_check("queue", q.get("level") == "ok",
                              2 if q.get("level") == "critical" else
                              1 if q.get("level") == "warn" else 1,
                              "队列 %s/%s 条（%s%%）" % (q.get("rows"), q.get("max_rows"),
                                                        q.get("percent")),
                              rows=q.get("rows"), max_rows=q.get("max_rows"),
                              percent=q.get("percent")))
    except Exception as exc:
        out.append(_check("queue", False, 2, "队列检查失败: %s" % exc))
    # 磁盘
    try:
        info = S.system_info()
        disk = info.get("disk") or {}
        pct = disk.get("used_percent")
        if pct is not None:
            sev = 3 if pct >= 90 else 2 if pct >= 80 else 1
            out.append(_check("disk", pct < 90, sev,
                              "根分区已用 %s%%（剩余 %s）" % (pct, disk.get("free_bytes")),
                              percent=pct))
    except Exception as exc:
        out.append(_check("disk", False, 2, "磁盘检查失败: %s" % exc))
    # 证书到期
    security = cfg.get("security") or {}
    https = security.get("https") or {}
    if https.get("enabled"):
        for name, (path, label) in CERT_PATHS.items():
            if name == "vpn" and not (cfg.get("vpn") or {}).get("enabled"):
                continue
            days, detail = _cert_days(path)
            if days is None:
                out.append(_check("cert:%s" % name, False, 2, "%s: %s" % (label, detail)))
            else:
                sev = 3 if days < 15 else 2 if days < 30 else 1
                out.append(_check("cert:%s" % name, days >= 15, sev,
                                  "%s: %s（剩余 %d 天）" % (label, detail, days),
                                  days=days))
    # VPN 状态
    if (cfg.get("vpn") or {}).get("enabled"):
        try:
            snap = S.vpn_status(cfg)
            state = str(snap.get("state") or "unknown")
            ok = state in ("established", "up", "connected")
            out.append(_check("vpn", ok, 1, "IPsec 状态: %s" % state, state=state))
        except Exception as exc:
            out.append(_check("vpn", False, 2, "IPsec 状态读取失败: %s" % exc))
    return out


def _make_client(slave):
    if str(slave.get("mode", "tcp")).lower() == "rtu":
        from pymodbus.client.sync import ModbusSerialClient
        return ModbusSerialClient(method="rtu", port=slave["device"],
                                  baudrate=int(slave.get("baudrate", 9600)),
                                  timeout=3)
    from pymodbus.client.sync import ModbusTcpClient
    return ModbusTcpClient(host=slave["host"], port=int(slave.get("port", 502)),
                           timeout=3)


def probe_slave(cfg, slave_id, client_factory=None, timeout=3.0):
    """只读探测一台从机；MQTT 从机返回最后数据年龄，不建 Modbus 连接。"""
    found = [s for s in _slave_defs(cfg) if s["id"] == slave_id]
    if not found:
        raise ValueError("未知从机: %s" % slave_id)
    slave = found[0]
    started = time.time()
    if slave["mode"] == "mqtt":
        rt = [x for x in _runtime(cfg) if x["id"] == slave_id][0]
        age = None
        if rt.get("last_ts"):
            try:
                age = int(time.time() - time.mktime(time.strptime(
                    str(rt["last_ts"])[:19], "%Y-%m-%dT%H:%M:%S")))
            except (ValueError, OverflowError):
                age = None
        return {"slave_id": slave_id, "mode": "mqtt", "ok": bool(rt.get("online")),
                "latency_ms": 0, "age_seconds": age, "values": {},
                "raw": {}, "error": rt.get("error"),
                "last_ts": rt.get("last_ts")}
    client = None
    try:
        client = (client_factory or _make_client)(slave)
        if not client.connect():
            raise IOError("连接从机失败: %s:%s" % (slave.get("host"), slave.get("port")))
        data = MM.read_points_raw(client, slave)
        return {"slave_id": slave_id, "mode": slave["mode"], "ok": True,
                "latency_ms": int((time.time() - started) * 1000),
                "values": {k: v["value"] for k, v in data.items()},
                "raw": {k: v["raw"] for k, v in data.items()},
                "error": None}
    except Exception as exc:
        return {"slave_id": slave_id, "mode": slave["mode"], "ok": False,
                "latency_ms": int((time.time() - started) * 1000),
                "values": {}, "raw": {}, "error": str(exc)[:300]}
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def probe_all(cfg):
    return [probe_slave(cfg, s["id"]) for s in _slave_defs(cfg)]


def collect(cfg, runner=None):
    units = []
    try:
        units = S.services_status()
    except Exception:
        units = []
    return {
        "time": _now(),
        "version": VERSION,
        "device": (cfg.get("gateway") or {}).get("device_id"),
        "site": (cfg.get("gateway") or {}).get("site"),
        "host": S.host_summary(),
        "services": units,
        "queue": S.queue_stats(),
        "slaves": _runtime(cfg),
        "checks": checks(cfg, runner=runner),
    }


def _sanitize(value, key=""):
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if re.search(r"(token|password|passwd|secret|private|aka[_-]?k|aka[_-]?opc)",
                         str(k), re.IGNORECASE):
                out[k] = ""
            else:
                out[k] = _sanitize(v, str(k))
        return out
    if isinstance(value, list):
        return [_sanitize(v, key) for v in value]
    return value


def export(cfg):
    cfg = mask_secrets(cfg or {})
    cfg = _sanitize(cfg)
    state = _sanitize(read_state() or {})
    logs = {}
    for unit in S.UNITS:
        try:
            lines = S.service_logs(unit, 100)
        except Exception as exc:
            lines = ["读取失败: %s" % exc]
        logs[unit] = [ln for ln in lines if not _SECRET_LINE.search(ln)]
    payload = {
        "filename": "gw-diag-%s-%s.json" % (
            (cfg.get("gateway") or {}).get("device_id") or "gateway",
            time.strftime("%Y%m%d-%H%M%S")),
        "generated_at": _now(),
        "data": {"config": cfg, "state": state, "checks": checks(cfg),
                 "logs": logs},
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if len(text.encode("utf-8")) > 1024 * 1024:
        payload["data"].pop("logs", None)
    return payload
