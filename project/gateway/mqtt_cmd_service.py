#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gateway-mqtt-cmd —— MQTT 下行控制。

订阅 <topic_prefix>/cmd/<slave_id>，校验后写入 state.control_cmd；
control 服务在下一轮执行并清除。服务本身不直接写 Modbus，避免绕过
规则/安全值与写回读校验。
"""
import os
import sys
import threading
import time

sys.path.insert(0, "/opt/gateway")
from common import STATE_PATH, get_logger, load_config, update_state
from mqtt_cmd import apply_command, build_command

log = get_logger("mqtt-cmd")


def _mqtt(cfg):
    return (cfg or {}).get("mqtt") or {}


def _settings(cfg):
    p = ((cfg or {}).get("protocols") or {}).get("mqtt_cmd") or {}
    return p


class CommandService:
    def __init__(self, cfg, state_path=None, clock=time.time):
        self.cfg = cfg or {}
        self.enabled = bool(_settings(self.cfg).get("enabled"))
        self.mqtt = _mqtt(self.cfg)
        self.prefix = str(self.mqtt.get("topic_prefix") or "gateway/rk3588").strip("/")
        self.state_path = state_path or os.environ.get("GATEWAY_STATE_PATH") or STATE_PATH
        self.clock = clock
        self.allowed = set()
        for i, raw in enumerate(((self.cfg.get("modbus") or {}).get("slaves") or [])):
            item = dict(raw or {})
            if item.get("enabled", True):
                self.allowed.add(str(item.get("id") or "slave-%d" % (i + 1)))

    def handle(self, topic, raw, now=None):
        if not self.enabled:
            return False
        try:
            cmd = build_command(topic, raw, self.prefix, self.allowed, now or self.clock())
        except ValueError as exc:
            log.warning("下行命令被拒绝 %s: %s", topic, exc)
            return False
        try:
            update_state(lambda st: (apply_command(cmd, st), None)[1], self.state_path)
        except Exception as exc:
            log.warning("下行命令落库失败: %s", exc)
            return False
        log.info("[%s] MQTT 下行控制 level=%s", cmd["slave_id"], cmd["level"])
        return True


def _tls_kwargs(m):
    """MQTT 下行客户端 TLS 参数：与 uplink/ingest 一致，使用客户端证书。"""
    if not m.get("tls_enabled"):
        return None
    kwargs = {"ca_certs": m.get("client_ca") or m.get("tls_ca")
              or "/etc/gateway/tls/ca.crt"}
    if m.get("mtls_enabled"):
        kwargs["certfile"] = m.get("client_cert") or ""
        kwargs["keyfile"] = m.get("client_key") or ""
    return kwargs


def new_client(client_id, service):
    import paho.mqtt.client as mqtt
    m = service.mqtt
    connected = threading.Event()

    def on_connect(c, userdata, flags, rc):
        if rc == 0:
            connected.set()
            topic = "%s/cmd/+" % service.prefix
            c.subscribe(topic, qos=int(m.get("qos", 1)))
            log.info("已连接 broker，订阅 %s", topic)
        else:
            log.warning("MQTT 连接被拒 rc=%s", rc)

    def on_disconnect(c, userdata, rc):
        connected.clear()

    def on_message(c, userdata, msg):
        try:
            service.handle(msg.topic, msg.payload)
        except Exception as exc:
            log.warning("处理下行命令失败 %s: %s", msg.topic, exc)

    if hasattr(mqtt, "CallbackAPIVersion"):
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=client_id)
        # paho 2.x 的 VERSION1 回调签名与 1.x 一致
    else:
        client = mqtt.Client(client_id=client_id)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    tls_kwargs = _tls_kwargs(m)
    if tls_kwargs is not None:
        client.tls_set(**tls_kwargs)
        client.tls_insecure_set(False)
    if m.get("username"):
        client.username_pw_set(m.get("username"), m.get("password") or "")
    client.reconnect_delay_set(min_delay=1, max_delay=60)
    return client, connected


def main():
    cfg = load_config()
    service = CommandService(cfg)
    if not service.enabled:
        log.info("MQTT 下行控制未启用，退出")
        return 0
    m = service.mqtt
    client = None
    while True:
        if client is None:
            try:
                from common import load_config as _load  # noqa: F401
                client, connected = new_client(
                    str((cfg.get("gateway") or {}).get("device_id") or "gateway") + "-cmd",
                    service)
                port = int(m.get("port", 1883))
                if m.get("tls_enabled") and port == 1883:
                    port = int(m.get("mqtts_port") or 8883)
                client.connect(m.get("host") or "127.0.0.1", port,
                               int(m.get("keepalive", 60)))
                client.loop_start()
                if not connected.wait(10):
                    raise IOError("连接超时(10s)")
                log.info("MQTT 下行控制已启用: %s/cmd/<slave>", service.prefix)
            except Exception as exc:
                log.warning("连不上 broker (%s)，5s 后重试", exc)
                try:
                    if client is not None:
                        client.loop_stop()
                        client.disconnect()
                except Exception:
                    pass
                client = None
                time.sleep(5)
                continue
        time.sleep(1.0)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
