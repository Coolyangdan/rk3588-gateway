#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gateway-mqtt-ingest —— MQTT 从机接入（情况 B：从机发布，网关订阅）

与 Modbus 采集并列：每台从机在「从机管理」里选 mode=mqtt 后，
本服务订阅 <topic_prefix>/slave/<id>/telemetry，把遥测写进与
Modbus 从机相同的历史/报警/共享状态/上传队列，Web 与 HMI 无需区分来源。
"""
import json
import math
import os
import sys
import threading
import time
from datetime import datetime

sys.path.insert(0, "/opt/gateway")
from common import (STATE_PATH, EventQueue, get_logger, load_config, read_state,
                    update_state)
from rules import evaluate_hits

try:
    from dbwriter import DBWriter
except Exception:            # 极简测试环境可能没有 MySQL 依赖
    DBWriter = None

log = get_logger("mqtt-ingest")

TEMP_MIN, TEMP_MAX = -100.0, 300.0
PRESS_MIN, PRESS_MAX = 0.0, 10000.0


def _mqtt_conf(cfg):
    return (cfg or {}).get("mqtt") or {}


def _configured_slaves(cfg):
    """只取 mode=mqtt 且 enabled 的从机；返回 {id: {id,name}}。"""
    out = {}
    modbus = (cfg or {}).get("modbus") or {}
    for i, raw in enumerate(modbus.get("slaves") or []):
        item = dict(raw or {})
        if str(item.get("mode") or "").lower() != "mqtt":
            continue
        if not item.get("enabled", True):
            continue
        sid = str(item.get("id") or "slave-%d" % (i + 1))
        out[sid] = {"id": sid, "name": item.get("name") or sid}
    return out


def parse_topic(topic, prefix):
    """<prefix>/slave/<id>/telemetry → id；不匹配返回 None。"""
    prefix = str(prefix or "").strip("/")
    topic = str(topic or "").strip("/")
    head = prefix + "/slave/"
    if not topic.startswith(head):
        return None
    rest = topic[len(head):].split("/")
    if len(rest) != 2 or rest[1] != "telemetry" or not rest[0]:
        return None
    return rest[0]


def parse_ts(value, now=None):
    """接受 ISO8601（含 Z/时区）或 "YYYY-MM-DD HH:MM:SS"；缺省取当前时间。"""
    if value in (None, ""):
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError("ts 格式需 ISO8601")
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _number(payload, key, low, high, label):
    if key not in payload:
        raise ValueError("缺少 %s" % key)
    raw = payload.get(key)
    if isinstance(raw, bool):
        raise ValueError("%s 必须是数字" % label)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("%s 必须是数字" % label)
    if not math.isfinite(value):
        raise ValueError("%s 不是有限数" % label)
    if not low <= value <= high:
        raise ValueError("%s 超出范围 %s~%s" % (label, low, high))
    return value


def parse_payload(raw, now=None):
    """校验并归一化一条遥测；返回 (slave_id, ts, temperature, pressure)。"""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except ValueError:
            raise ValueError("payload 不是合法 JSON")
    else:
        payload = raw
    if not isinstance(payload, dict):
        raise ValueError("payload 必须是 JSON 对象")
    sid = str(payload.get("slave_id") or "").strip()
    if not sid:
        raise ValueError("缺少 slave_id")
    ts = parse_ts(payload.get("ts"), now)
    temperature = _number(payload, "temperature", TEMP_MIN, TEMP_MAX, "temperature")
    pressure = _number(payload, "pressure", PRESS_MIN, PRESS_MAX, "pressure")
    return sid, ts, temperature, pressure


class Ingestor:
    """把一条 MQTT 遥测并入网关现有的历史/报警/状态/上传链路。"""

    def __init__(self, cfg, queue=None, writer=None, state_path=None, clock=time.time):
        self.cfg = cfg or {}
        mqtt = _mqtt_conf(self.cfg)
        self.enabled = bool(mqtt.get("ingest_enabled", True))
        self.prefix = str(mqtt.get("topic_prefix") or "gateway/rk3588").strip("/")
        try:
            self.timeout = float(mqtt.get("offline_timeout", 15))
        except (TypeError, ValueError):
            self.timeout = 15.0
        self.timeout = min(300.0, max(5.0, self.timeout))
        self.state_path = state_path or os.environ.get("GATEWAY_STATE_PATH") or STATE_PATH
        self.clock = clock
        self.slaves = _configured_slaves(self.cfg)
        self.queue = queue
        self.writer = writer
        self._seen = {}
        self._offline = set()

    # ---------- 配置 ----------
    def topic(self, slave_id):
        return "%s/slave/%s/telemetry" % (self.prefix, slave_id)

    def reload_slaves(self):
        self.slaves = _configured_slaves(self.cfg)
        return self.slaves

    # ---------- 状态 ----------
    def _state(self):
        st = read_state(self.state_path)
        return st if isinstance(st, dict) else {}

    def _ng_streak(self, st, sid):
        slaves = st.get("slaves")
        if isinstance(slaves, dict) and isinstance(slaves.get(sid), dict):
            return int(slaves[sid].get("ng_streak") or 0)
        return int(st.get("ng_streak", 0) or 0)

    def _legacy(self, sid):
        return sid == "slave-1" and len(self.slaves) == 1

    def mark_offline(self, sid):
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.clock()))
        def mutate(st):
            slaves = st.get("slaves")
            if not isinstance(slaves, dict):
                slaves = {}
            cur = slaves.get(sid) if isinstance(slaves.get(sid), dict) else {}
            cur.update({
                "online": False,
                "ts": ts,
                "last_ts": cur.get("last_ts"),
                "temperature": None,
                "pressure": None,
                "level": None,
                "alarms": [],
                "ng_streak": int(cur.get("ng_streak") or 0),
                "error": "MQTT 超时",
            })
            slaves[sid] = cur
            st["slaves"] = slaves
            if self._legacy(sid):
                for key in ("online", "ts", "last_ts", "temperature", "pressure",
                            "level", "alarms", "error"):
                    st[key] = cur.get(key)
        update_state(mutate, self.state_path)

    def watchdog(self, now=None):
        """超过 offline_timeout 没有遥测的 mqtt 从机标记为未接入。"""
        now = self.clock() if now is None else now
        for sid in self.slaves:
            if sid in self._offline:
                continue
            seen = self._seen.get(sid)
            if seen is None:
                continue
            if now - seen > self.timeout:
                self.mark_offline(sid)
                self._offline.add(sid)
                log.warning("[%s] MQTT 超时 %.0fs，标记未接入", sid, now - seen)

    # ---------- 消息 ----------
    def handle(self, topic, raw, now=None):
        """处理一条消息；有效返回 True，丢弃返回 False（丢弃原因写日志）。"""
        if not self.enabled:
            return False
        now = self.clock() if now is None else now
        sid = parse_topic(topic, self.prefix)
        if sid is None:
            log.warning("忽略非本网关主题: %s", topic)
            return False
        if sid not in self.slaves:
            log.warning("[%s] 不是已启用的 MQTT 从机，丢弃 %s", sid, topic)
            return False
        try:
            payload_sid, ts, temperature, pressure = parse_payload(raw, now)
        except ValueError as exc:
            log.warning("[%s] 遥测非法: %s", sid, exc)
            return False
        if payload_sid != sid:
            log.warning("[%s] slave_id=%s 与主题不一致，丢弃", sid, payload_sid)
            return False

        st = self._state()
        slaves_state = st.get("slaves")
        cur = slaves_state.get(sid) if isinstance(slaves_state, dict) else {}
        if isinstance(cur, dict) and cur.get("last_ts") and ts < str(cur["last_ts"]):
            log.warning("[%s] 过期遥测 %s < %s，丢弃", sid, ts, cur["last_ts"])
            return False

        values = {"temperature": temperature, "pressure": pressure}
        level, notes, hits = evaluate_hits(values, self._ng_streak(st, sid),
                                           self.cfg.get("rules") or [])
        telemetry = {
            "device_id": (self.cfg.get("gateway") or {}).get("device_id"),
            "site": (self.cfg.get("gateway") or {}).get("site"),
            "ts": ts,
            "temperature": round(temperature, 1),
            "pressure": round(pressure, 1),
            "level": level,
            "alarms": notes,
            "slave_id": sid,
            "slave_name": self.slaves[sid].get("name") or sid,
            "transport": "mqtt",
        }
        if self.queue is not None:
            self.queue.enqueue("%s/telemetry" % self.prefix, telemetry)
        if self.writer is not None:
            self.writer.submit("history", {
                "ts": ts, "slave_id": sid, "temperature": round(temperature, 1),
                "pressure": round(pressure, 1), "level": level,
                "raw": {"alarms": notes, "mqtt": {"topic": topic}},
            })
            for hit in hits:
                self.writer.submit("alert", {
                    "ts": ts, "slave_id": sid, "rule_name": hit["rule_name"],
                    "level": hit["level"], "severity": hit["severity"],
                    "message": hit["message"], "value": hit["value"],
                })

        def mutate(state):
            slaves = state.get("slaves")
            if not isinstance(slaves, dict):
                slaves = {}
            prev = slaves.get(sid) if isinstance(slaves.get(sid), dict) else {}
            entry = {
                "online": True, "ts": ts, "last_ts": ts,
                "temperature": round(temperature, 1),
                "pressure": round(pressure, 1),
                "level": level, "alarms": notes,
                "ng_streak": int(prev.get("ng_streak") or 0),
                "error": None,
            }
            slaves[sid] = entry
            state["slaves"] = slaves
            if self._legacy(sid):
                for key in ("online", "ts", "last_ts", "temperature", "pressure",
                            "level", "alarms", "error"):
                    state[key] = entry[key]
        update_state(mutate, self.state_path)
        self._seen[sid] = now
        self._offline.discard(sid)
        if notes:
            log.info("[%s] %.1f℃ %.1fkPa 报警: %s", sid, temperature, pressure, "|".join(notes))
        else:
            log.info("[%s] %.1f℃ %.1fkPa 正常", sid, temperature, pressure)
        return True


def new_client(client_id, ingestor):
    """兼容 paho-mqtt 1.x/2.x；连上后订阅本网关的 MQTT 从机主题。"""
    import paho.mqtt.client as mqtt
    mqtt_cfg = _mqtt_conf(ingestor.cfg)
    connected = threading.Event()

    def on_message(c, userdata, msg):
        try:
            ingestor.handle(msg.topic, msg.payload)
        except Exception as exc:      # 单条坏消息不能拖垮订阅线程
            log.warning("处理消息失败 %s: %s", msg.topic, exc)

    if hasattr(mqtt, "CallbackAPIVersion"):
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)

        def on_connect(c, userdata, flags, reason_code, properties):
            if reason_code == 0:
                connected.set()
                topic = "%s/slave/+/telemetry" % ingestor.prefix
                c.subscribe(topic, qos=int(mqtt_cfg.get("qos", 1)))
                log.info("已连接 broker，订阅 %s", topic)
            else:
                log.warning("MQTT 连接被拒 rc=%s", reason_code)

        def on_disconnect(c, userdata, flags, reason_code, properties):
            connected.clear()
            if reason_code != 0:
                log.warning("MQTT 意外断开 rc=%s", reason_code)
    else:
        client = mqtt.Client(client_id=client_id)

        def on_connect(c, userdata, flags, rc):
            if rc == 0:
                connected.set()
                topic = "%s/slave/+/telemetry" % ingestor.prefix
                c.subscribe(topic, qos=int(mqtt_cfg.get("qos", 1)))
                log.info("已连接 broker，订阅 %s", topic)
            else:
                log.warning("MQTT 连接被拒 rc=%s", rc)

        def on_disconnect(c, userdata, rc):
            connected.clear()
            if rc != 0:
                log.warning("MQTT 意外断开 rc=%s", rc)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    if mqtt_cfg.get("tls_enabled"):
        kwargs = {"ca_certs": (mqtt_cfg.get("client_ca")
                               or mqtt_cfg.get("tls_ca")
                               or "/etc/gateway/tls/ca.crt")}
        if mqtt_cfg.get("mtls_enabled"):
            kwargs["certfile"] = mqtt_cfg.get("client_cert") or ""
            kwargs["keyfile"] = mqtt_cfg.get("client_key") or ""
        client.tls_set(**kwargs)
        client.tls_insecure_set(False)
    if mqtt_cfg.get("username"):
        client.username_pw_set(mqtt_cfg.get("username"), mqtt_cfg.get("password") or "")
    client.reconnect_delay_set(min_delay=1, max_delay=60)
    return client, connected

def _connect(client, mqtt_cfg, connected):
    port = int(mqtt_cfg.get("port", 1883))
    if mqtt_cfg.get("tls_enabled") and port == 1883:
        port = int(mqtt_cfg.get("mqtts_port") or 8883)
    client.connect(mqtt_cfg.get("host") or "127.0.0.1", port,
                   int(mqtt_cfg.get("keepalive", 60)))
    client.loop_start()
    if not connected.wait(10):
        raise IOError("连接 broker 超时(10s)")


def main():
    cfg = load_config()
    mqtt_cfg = _mqtt_conf(cfg)
    ingestor = Ingestor(cfg)
    if not ingestor.slaves:
        log.info("没有启用的 MQTT 从机；服务空转（添加后保存会重启本服务）")
        while True:
            time.sleep(60)
    if not ingestor.enabled:
        log.info("mqtt.ingest_enabled=false，服务空转")
        while True:
            time.sleep(60)

    ingestor.queue = EventQueue(cfg)
    if DBWriter is not None and (cfg.get("database") or {}).get("enabled", False):
        ingestor.writer = DBWriter()
    device_id = str((cfg.get("gateway") or {}).get("device_id") or "gateway")
    client_id = device_id + "-ingest"
    reconnect = float(mqtt_cfg.get("reconnect_delay", 5))
    log.info("mqtt-ingest 启动: broker=%s:%s 订阅=%s 从机=%s 超时=%.0fs",
             mqtt_cfg.get("host"), mqtt_cfg.get("port"),
             "%s/slave/+/telemetry" % ingestor.prefix,
             ",".join(sorted(ingestor.slaves)), ingestor.timeout)

    client = None
    while True:
        if client is None:
            try:
                client, connected = new_client(client_id, ingestor)
                _connect(client, mqtt_cfg, connected)
            except Exception as exc:
                log.warning("连不上 broker (%s)，%.0fs 后重试", exc, reconnect)
                if client is not None:
                    try:
                        client.loop_stop()
                        client.disconnect()
                    except Exception:
                        pass
                client = None
                time.sleep(reconnect)
                continue
        ingestor.watchdog()
        time.sleep(1.0)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
