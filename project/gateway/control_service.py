#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gateway-control —— 下行数据闭环

职责: 轮询 Modbus 从机 -> 读温度/压力 -> 跑规则引擎 -> 写控制寄存器 -> 事件入本地队列
不负责上云(交给 gateway-uplink), 也不负责 AI(交给 gateway-detect)。
三块服务解耦: 任何一块挂了, 另外两块照常跑。

多从机: config.modbus.slaves 非空时逐个轮询；没有该列表时保持原来的单从机行为。
"""
import os
import signal
import sys
import threading
import time

sys.path.insert(0, "/opt/gateway")
from common import (load_config, get_logger, EventQueue, read_state, update_state,
                    read_vpn_status, image_snapshot)
from rules import (compare, rule_level as _rule_level,
                   rule_severity as _rule_severity, evaluate_hits as _evaluate_hits)
import modbus_map as MM
from dbwriter import DBWriter
from notifier import Notifier, build_event

log = get_logger("control")
cfg = load_config()
queue = EventQueue(cfg)
DB_ON = bool((cfg.get("database") or {}).get("enabled", False))
_db_writer = None
DB_SLAVE_ID = "slave-1"   # 单从机兼容 id，与页面默认值一致
STATE_FILE = os.environ.get("GATEWAY_STATE_PATH") or "/var/lib/gateway/state.json"

M = cfg["modbus"]
REGS = M["regs"]
UNIT = int(M.get("unit_id", 1))
POLL = float(M.get("poll_interval", 1.0))
RULES = cfg.get("rules", [])
TOPIC = cfg["mqtt"]["topic_prefix"] + "/telemetry"
DEVICE_ID = cfg["gateway"]["device_id"]

CONTROL_CFG = cfg.get("control") or {}
SAFE_LEVEL = int(CONTROL_CFG.get("safe_level", 0))
SAFE_ON_START = bool(CONTROL_CFG.get("safe_on_start", True))
SAFE_ON_OFFLINE = bool(CONTROL_CFG.get("safe_write_on_offline", False))
SAFE_ON_EXIT = bool(CONTROL_CFG.get("safe_write_on_exit", False))
VERIFY_READBACK = bool(CONTROL_CFG.get("verify_readback", True))
WRITE_ON_CHANGE = bool(CONTROL_CFG.get("write_on_change", True))
HEARTBEAT_REG = int(CONTROL_CFG.get("heartbeat_register", 0) or 0)
HEARTBEAT_PERIOD = float(CONTROL_CFG.get("heartbeat_period", 5) or 5)
_last = {}          # sid -> {"level": int, "hb_ts": float, "hb": int}
_stop = threading.Event()
_notifier = None


class ControlVerifyError(IOError):
    """控制寄存器写后回读不一致。"""


def _slave_list(conf):
    """把 config.modbus 归一成从机列表；slaves 为空时回退到单从机。"""
    modbus = conf.get("modbus") or {}
    base_regs = dict(modbus.get("regs") or {})
    items = modbus.get("slaves")
    out = []
    if isinstance(items, list) and items:
        for i, raw in enumerate(items):
            item = dict(raw or {})
            sid = str(item.get("id") or "slave-%d" % (i + 1))
            regs = dict(base_regs)
            regs.update(item.get("regs") or {})
            out.append({
                "id": sid,
                "name": item.get("name") or sid,
                "mode": str(item.get("mode") or modbus.get("mode", "tcp")).lower(),
                "host": item.get("host") or modbus.get("host"),
                "port": int(item.get("port") or modbus.get("port", 502)),
                "device": item.get("device") or modbus.get("device"),
                "baudrate": int(item.get("baudrate") or modbus.get("baudrate", 9600)),
                "unit_id": int(item.get("unit_id", 1)),
                "safe_level": int(item.get("safe_level", SAFE_LEVEL)),
                "regs": regs,
                "enabled": bool(item.get("enabled", True)),
            })
    if not out:
        out.append({
            "id": DB_SLAVE_ID,
            "name": "主从机",
            "mode": str(modbus.get("mode", "tcp")).lower(),
            "host": modbus.get("host"),
            "port": int(modbus.get("port", 502)),
            "device": modbus.get("device"),
            "baudrate": int(modbus.get("baudrate", 9600)),
            "unit_id": int(modbus.get("unit_id", 1)),
            "safe_level": int(modbus.get("safe_level", SAFE_LEVEL)),
            "regs": base_regs,
            "enabled": True,
        })
    return out


SLAVES = _slave_list(cfg)

# IPsec 隧道状态(阶段 4)。enabled=false 时整个功能不参与, 零开销。
VPN_CFG = cfg.get("vpn") or {}
VPN_ENABLED = bool(VPN_CFG.get("enabled", False))
_vpn_cache = {"ts": 0.0, "val": None}

# 镜像身份(启动时读一次就够: 一台上电期间镜像不会变)
IMAGE_INFO = image_snapshot(cfg)


def vpn_snapshot():
    """隧道状态。每 status_interval 秒才真去 spawn 一次 swanctl。"""
    if not VPN_ENABLED:
        return None
    try:
        interval = float(VPN_CFG.get("status_interval", 30))
    except (TypeError, ValueError):
        interval = 30.0
    now = time.time()
    if _vpn_cache["val"] is None or now - _vpn_cache["ts"] >= interval:
        snap = read_vpn_status(cfg)
        if isinstance(snap, dict):
            # 认证方式跟状态一起上报: 云端不连板子也能看出这条隧道用的是哪种认证
            snap["auth"] = VPN_CFG.get("auth") or "psk"
        _vpn_cache["val"] = snap
        _vpn_cache["ts"] = now
    return _vpn_cache["val"]


def make_client(slave=None):
    """按从机配置创建 Modbus 客户端。mode=rtu 走串口, 否则走 TCP。"""
    s = slave or SLAVES[0]
    if str(s.get("mode", "tcp")).lower() == "rtu":
        from pymodbus.client.sync import ModbusSerialClient
        return ModbusSerialClient(
            method="rtu",
            port=s["device"],
            baudrate=int(s.get("baudrate", 9600)),
            timeout=2,
        )
    from pymodbus.client.sync import ModbusTcpClient
    return ModbusTcpClient(host=s["host"], port=int(s.get("port", 502)), timeout=3)


def read_block(client, start, count, unit=None):
    """读一段保持寄存器。pymodbus 2.5.3 用关键字传 unit。"""
    rr = client.read_holding_registers(address=start, count=count,
                                       unit=int(unit if unit is not None else UNIT))
    if rr is None or getattr(rr, "isError", lambda: False)():
        raise IOError("read_holding_registers(address=%s,count=%s) 失败: %s"
                      % (start, count, rr))
    return rr.registers


def read_values(client, slave=None):
    """按协议映射读取温度和压力，返回工程量（℃，kPa）。"""
    s = slave or SLAVES[0]
    return MM.read_points(client, s, ("temperature", "pressure"))


def _level_text(value):
    if value is None:
        return "—"
    return "%.1f" % float(value)


def _notify():
    global _notifier
    if _notifier is None:
        _notifier = Notifier(cfg)
    return _notifier


def _alert_fp(slave_id, rule_name, level):
    return "%s|%s|%s" % (slave_id, rule_name, int(level))


def _update_alert_state(slave, hits, ts):
    """按故障生命周期更新 state.alert_active；只在新增/恢复时写 DB 并外发。"""
    sid = slave["id"]
    st = read_state(STATE_FILE) or {}
    previous = st.get("alert_active") if isinstance(st.get("alert_active"), dict) else {}
    previous = dict((k, dict(v or {})) for k, v in previous.items())
    current = {}
    writer = db_writer()
    for hit in hits:
        fp = _alert_fp(sid, hit["rule_name"], hit["level"])
        old = previous.get(fp)
        if old:
            old["last_seen"] = ts
            old["count"] = int(old.get("count", 1)) + 1
            current[fp] = old
            if writer is not None:
                writer.submit("alert_update", {
                    "fingerprint": fp, "last_seen": ts, "count": old["count"],
                })
            continue
        row = {
            "fingerprint": fp,
            "slave_id": sid,
            "rule_name": hit["rule_name"],
            "level": int(hit["level"]),
            "severity": int(hit["severity"]),
            "message": hit["message"],
            "value": hit.get("value"),
            "first_seen": ts,
            "last_seen": ts,
            "count": 1,
        }
        current[fp] = row
        if writer is not None:
            writer.submit("alert", dict(row, ts=ts))
        _notify().notify(build_event(dict(row, ts=ts), "active"))
    for fp, old in previous.items():
        if fp in current:
            continue
        # 已恢复：同一条报警补 cleared_at，不再新增一行。
        if writer is not None:
            writer.submit("alert_update", {
                "fingerprint": fp, "last_seen": ts, "cleared_at": ts,
            })
        event = dict(old, ts=ts, cleared_at=ts)
        _notify().notify(build_event(event, "recovery"))
    # 合并写回，保留其它服务写入的字段
    def mutate(s):
        s["alert_active"] = current
    try:
        update_state(mutate, STATE_FILE)
    except Exception as exc:
        log.warning("alert_active 写入失败: %s", exc)


def _clear_alerts(slave, ts):
    """从机离线：把该从机的活动报警全部转恢复。"""
    st = read_state(STATE_FILE) or {}
    previous = st.get("alert_active") if isinstance(st.get("alert_active"), dict) else {}
    current = {}
    writer = db_writer()
    for fp, old in previous.items():
        if str((old or {}).get("slave_id")) != slave["id"]:
            current[fp] = old
            continue
        if writer is not None:
            writer.submit("alert_update", {
                "fingerprint": fp, "last_seen": ts, "cleared_at": ts,
            })
        _notify().notify(build_event(dict(old or {}, ts=ts, cleared_at=ts), "recovery"))
    try:
        def mutate(s):
            s["alert_active"] = current
        update_state(mutate, STATE_FILE)
    except Exception as exc:
        log.warning("alert_active 清理失败: %s", exc)


def write_control(client, level, slave=None, force=False):
    """按映射写控制点；变化才写、可回读、按周期写心跳。

    返回 True 表示实际写了控制寄存器；False 表示同值跳过。
    """
    s = slave or SLAVES[0]
    sid = s["id"]
    try:
        if "control" not in MM.normalize_regs(s.get("regs") or {}):
            return False
    except ValueError:
        return False
    now = time.time()
    mem = _last.setdefault(sid, {"level": None, "hb_ts": 0.0, "hb": 0,
                                 "client_id": None})
    client_changed = mem.get("client_id") != id(client)
    try:
        level_f = float(level)
    except (TypeError, ValueError):
        raise ValueError("控制值必须是数字")
    changed = mem["level"] is None or abs(float(mem["level"]) - level_f) > 1e-9 \
        or client_changed
    due_hb = HEARTBEAT_REG > 0 and (now - float(mem.get("hb_ts") or 0) >= HEARTBEAT_PERIOD)
    if WRITE_ON_CHANGE and not changed and not force and not due_hb:
        return False
    if changed or force:
        MM.write_point(client, s, "control", level_f)
        if VERIFY_READBACK:
            got = MM.read_control(client, s)
            if abs(float(got) - level_f) > 1e-6:
                raise ControlVerifyError(
                    "控制回读不一致: 写=%s 读=%s" % (level, got))
        mem["level"] = level_f
        mem["client_id"] = id(client)
    if HEARTBEAT_REG > 0 and (due_hb or force):
        mem["hb"] = (int(mem.get("hb") or 0) + 1) % 65535
        rq = client.write_register(address=HEARTBEAT_REG, value=mem["hb"],
                                   unit=int(s.get("unit_id", UNIT)))
        if rq is None or getattr(rq, "isError", lambda: False)():
            raise IOError("write_register(heartbeat) 失败: %s" % rq)
        mem["hb_ts"] = now
    return True


def _safe_write(slave, reason):
    """断线/退出时尽力写安全值；失败只记日志和报警，不阻塞主循环。"""
    if str(slave.get("mode", "")).lower() == "mqtt":
        return False
    client = None
    try:
        client = make_client(slave)
        if not client.connect():
            raise IOError("连接从机失败，无法写安全值")
        write_control(client, int(slave.get("safe_level", SAFE_LEVEL)), slave, force=True)
        log.warning("[%s] %s：已写安全值 %s", slave["id"], reason,
                    slave.get("safe_level", SAFE_LEVEL))
        return True
    except Exception as exc:
        log.error("[%s] %s：安全值写入失败: %s", slave.get("id"), reason, exc)
        sid = slave.get("id", "slave-1")
        ts = time.strftime("%Y-%m-%dT%H:%M:%S")
        writer = db_writer()
        if writer is not None:
            writer.submit("alert", {
                "fingerprint": _alert_fp(sid, "安全值写入失败", 2),
                "ts": ts, "slave_id": sid, "rule_name": "安全值写入失败",
                "level": 2, "severity": 3,
                "message": "安全值写入失败: %s" % str(exc)[:200],
                "value": None, "first_seen": ts, "last_seen": ts, "count": 1,
            })
        return False
    finally:
        try:
            if client is not None:
                client.close()
        except Exception:
            pass


def db_writer():
    """懒加载写线程: 只有配置打开 database 才启动，宿主测试零副作用。"""
    global _db_writer
    if not DB_ON:
        return None
    if _db_writer is None:
        _db_writer = DBWriter()
    return _db_writer


def evaluate_hits(values, ng_streak):
    """规则引擎详细版（包装 rules.py，RULES 仍由本模块持有，便于测试注入）。"""
    return _evaluate_hits(values, ng_streak, RULES)


def _ng_streak_for(state, slave_id):
    """单从机沿用顶层 ng_streak(检测服务写的)；多从机优先读各自的值。"""
    slaves = state.get("slaves")
    if isinstance(slaves, dict) and isinstance(slaves.get(slave_id), dict):
        if "ng_streak" in slaves[slave_id]:
            return int(slaves[slave_id].get("ng_streak") or 0)
    return int(state.get("ng_streak", 0))


def _take_control_cmd(state, slave_id, now=None, max_age=30.0):
    """取 MQTT/Modbus 写入的待执行控制命令；过期或非法返回 None。"""
    cmds = state.get("control_cmd") if isinstance(state, dict) else None
    cmd = cmds.get(slave_id) if isinstance(cmds, dict) else None
    if not isinstance(cmd, dict):
        return None
    try:
        ts = time.mktime(time.strptime(str(cmd.get("ts")), "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        ts = 0
    if (now or time.time()) - ts > max_age:
        return None
    try:
        level = int(cmd.get("level"))
    except (TypeError, ValueError):
        return None
    return level if level in (0, 1, 2) else None


def _clear_control_cmd(slave_id):
    try:
        def mutate(st):
            cmds = st.get("control_cmd")
            if isinstance(cmds, dict):
                cmds.pop(slave_id, None)
        update_state(mutate, STATE_FILE)
    except Exception as exc:
        log.warning("[%s] 控制命令清理失败: %s", slave_id, exc)



def _save_runtime(slave_id, runtime, legacy=False):
    """把从机运行态合并进 state.json，保留其它服务写入的字段。"""
    def mutate(st):
        slaves = st.get("slaves")
        if not isinstance(slaves, dict):
            slaves = {}
        slaves[slave_id] = runtime
        st["slaves"] = slaves
        if legacy:
            for key in ("online", "temperature", "pressure", "level", "alarms",
                        "ts", "last_ts", "error"):
                if key in runtime:
                    st[key] = runtime[key]
    try:
        update_state(mutate, STATE_FILE)
    except Exception as exc:
        log.warning("state.json 写入失败: %s", exc)


def poll_once(client, slave=None):
    """轮询一台从机。slave 为空时用第一台（保持单从机旧接口）。"""
    s = slave or SLAVES[0]
    sid = s["id"]
    single = len(SLAVES) == 1
    values = read_values(client, s)
    temperature = values.get("temperature")
    pressure = values.get("pressure")
    state = read_state(STATE_FILE)
    ng_streak = _ng_streak_for(state, sid)
    level, notes, hits = evaluate_hits(values, ng_streak)
    override = _take_control_cmd(state, sid)
    if override is not None:
        log.info("[%s] 执行下行控制命令 level=%s（规则等级 %s）", sid, override, level)
        level = override
    write_control(client, level, s)
    if override is not None:
        _clear_control_cmd(sid)
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    payload = {
        "device_id": DEVICE_ID,
        "site": cfg["gateway"].get("site"),
        "ts": ts,
        "temperature": temperature,
        "pressure": pressure,
        "level": level,
        "alarms": notes,
    }
    if not single or sid != DB_SLAVE_ID:
        payload["slave_id"] = sid
        payload["slave_name"] = s.get("name") or sid
    vpn = vpn_snapshot()
    if vpn is not None:
        payload["vpn"] = vpn
    if IMAGE_INFO:
        payload["image"] = IMAGE_INFO
    queue.enqueue(TOPIC, payload)

    # MySQL 异步写入：历史每条都写；报警只在规则命中时写。DB 断开时进 spool。
    writer = db_writer()
    if writer is not None:
        writer.submit("history", {
            "ts": ts,
            "slave_id": sid,
            "temperature": payload["temperature"],
            "pressure": payload["pressure"],
            "level": level,
            "raw": {"alarms": notes, "modbus": {"unit_id": s.get("unit_id", UNIT)}},
        })
    _update_alert_state(s, hits, ts)

    _save_runtime(sid, {
        "online": True,
        "ts": ts,
        "last_ts": ts,
        "temperature": payload["temperature"],
        "pressure": payload["pressure"],
        "level": level,
        "alarms": notes,
        "ng_streak": ng_streak,
        "error": None,
    }, legacy=single)

    log.info("[%s] 温度=%s℃ 压力=%skPa 控制=%d %s", sid,
             _level_text(temperature), _level_text(pressure),
             level, ("|".join(notes) if notes else "正常"))
    return level


def mark_offline(slave, error):
    """单台从机本轮失败：只更新它自己的在线状态，不影响其它从机。"""
    sid = slave["id"]
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    st = {}
    try:
        st = read_state(STATE_FILE)
        ng_streak = _ng_streak_for(st, sid)
    except Exception:
        ng_streak = 0
    _save_runtime(sid, {
        "online": False,
        "ts": ts,
        "last_ts": (st.get("slaves", {}).get(sid, {}) or {}).get("last_ts")
        if isinstance(st, dict) else None,
        "temperature": None,
        "pressure": None,
        "level": None,
        "alarms": [],
        "ng_streak": ng_streak,
        "error": str(error)[:300],
    }, legacy=len(SLAVES) == 1)
    _clear_alerts(slave, ts)
    if SAFE_ON_OFFLINE:
        _safe_write(slave, "从机通讯失败")


def _install_signals():
    def handle(signum, frame):
        log.warning("收到信号 %s，准备安全退出", signum)
        _stop.set()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, handle)
        except (ValueError, OSError):
            pass


def _startup_safe():
    if not SAFE_ON_START:
        return
    for slave in SLAVES:
        if not slave.get("enabled", True) or str(slave.get("mode", "")).lower() == "mqtt":
            continue
        client = None
        try:
            client = make_client(slave)
            if client.connect():
                write_control(client, int(slave.get("safe_level", SAFE_LEVEL)), slave, force=True)
                log.info("[%s] 启动安全值已写入 %s", slave["id"],
                         slave.get("safe_level", SAFE_LEVEL))
        except Exception as exc:
            log.warning("[%s] 启动安全值写入失败: %s", slave["id"], exc)
        finally:
            try:
                if client is not None:
                    client.close()
            except Exception:
                pass


def _shutdown_safe(clients=None):
    if not SAFE_ON_EXIT:
        return
    for slave in SLAVES:
        if not slave.get("enabled", True) or str(slave.get("mode", "")).lower() == "mqtt":
            continue
        client = (clients or {}).get(slave["id"])
        try:
            if client is not None and client.connect():
                write_control(client, int(slave.get("safe_level", SAFE_LEVEL)), slave, force=True)
                log.warning("[%s] 退出安全值已写入", slave["id"])
            else:
                _safe_write(slave, "进程退出")
        except Exception:
            _safe_write(slave, "进程退出")
        finally:
            try:
                if client is not None:
                    client.close()
            except Exception:
                pass


def main():
    once = "--once" in sys.argv
    _install_signals()
    log.info("control 启动: 从机=%d mode=%s poll=%.1fs 队列=%d 条",
             len(SLAVES), SLAVES[0].get("mode"), POLL, queue.size())
    _startup_safe()
    clients = {}
    try:
        while not _stop.is_set():
            ok_any = False
            for slave in SLAVES:
                if not slave.get("enabled", True):
                    continue
                if str(slave.get("mode", "")).lower() == "mqtt":
                    continue          # MQTT 从机由 gateway-mqtt-ingest 接管
                sid = slave["id"]
                client = clients.get(sid)
                try:
                    if client is None:
                        client = make_client(slave)
                        clients[sid] = client
                    if not client.connect():
                        raise IOError("连接从机失败 %s:%s" % (slave.get("host"), slave.get("port")))
                    poll_once(client, slave)
                    ok_any = True
                except Exception as exc:
                    log.warning("[%s] 本轮失败: %s", sid, exc)
                    mark_offline(slave, exc)
                    try:
                        client.close()
                    except Exception:
                        pass
                    clients.pop(sid, None)
            if once:
                log.info("--once 模式, 退出")
                return 0 if ok_any else 1
            _stop.wait(POLL)
    finally:
        if not once:
            _shutdown_safe(clients)
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
