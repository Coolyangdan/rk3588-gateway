#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gateway-uplink —— 上行数据闭环(断网续传)

从本地 SQLite 队列取事件 -> MQTT 发布 -> 发布成功才 ack 删除。
网络断了事件留在队列里, 恢复后按顺序补传, 一条不丢。
"""
import sys
import threading
import time

sys.path.insert(0, "/opt/gateway")
from common import load_config, get_logger, EventQueue

log = get_logger("uplink")
cfg = load_config()
queue = EventQueue(cfg)
M = cfg["mqtt"]
DEVICE_ID = cfg["gateway"]["device_id"]
RECONNECT = float(M.get("reconnect_delay", 5))
QOS = int(M.get("qos", 1))

_connected = threading.Event()


def _on_connect(client, userdata, flags, rc):
    if rc == 0:
        _connected.set()
        log.info("MQTT 已连接 %s:%s", M["host"], M["port"])
    else:
        log.warning("MQTT 连接被拒 rc=%s", rc)


def _on_disconnect(client, userdata, rc):
    _connected.clear()
    if rc != 0:
        log.warning("MQTT 意外断开 rc=%s", rc)


def new_client():
    """兼容 paho-mqtt 1.x 与 2.x (2.x 必须显式给 CallbackAPIVersion)。"""
    import paho.mqtt.client as mqtt
    if hasattr(mqtt, "CallbackAPIVersion"):
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=DEVICE_ID)
    else:
        c = mqtt.Client(client_id=DEVICE_ID)
    c.on_connect = _on_connect
    c.on_disconnect = _on_disconnect
    if M.get("tls_enabled"):
        kwargs = {"ca_certs": (M.get("client_ca") or M.get("tls_ca")
                               or "/etc/gateway/tls/ca.crt")}
        if M.get("mtls_enabled"):
            kwargs["certfile"] = M.get("client_cert") or ""
            kwargs["keyfile"] = M.get("client_key") or ""
        c.tls_set(**kwargs)
        c.tls_insecure_set(False)
    if M.get("username"):
        c.username_pw_set(M.get("username"), M.get("password") or "")
    c.reconnect_delay_set(min_delay=1, max_delay=60)
    return c


def connect():
    c = new_client()
    port = int(M.get("port", 1883))
    if M.get("tls_enabled") and port == 1883:
        port = int(M.get("mqtts_port") or 8883)
    c.connect(M["host"], port, int(M.get("keepalive", 60)))
    c.loop_start()
    if not _connected.wait(10):
        raise IOError("连接超时(10s)")
    return c


def main():
    client = None
    log.info("uplink 启动: broker=%s:%s topic前缀=%s 待发=%d 条",
             M["host"], M.get("port"), M["topic_prefix"], queue.size())
    while True:
        if client is None:
            try:
                client = connect()
            except Exception as e:
                log.warning("连不上 broker (%s), %.0fs 后重试; 队列已积压 %d 条",
                            e, RECONNECT, queue.size())
                time.sleep(RECONNECT)
                continue

        batch = queue.fetch(50)
        if not batch:
            time.sleep(1.0)
            continue

        done = []
        try:
            for ev in batch:
                info = client.publish(ev["topic"], ev["payload"], qos=QOS)
                if info.rc != 0:
                    raise IOError("publish rc=%s" % info.rc)
                info.wait_for_publish(timeout=5)
                done.append(ev["id"])
        except Exception as e:
            if done:
                queue.ack(done)   # 已成功的删掉, 没成功留着下次补传
            log.warning("上云中断: %s (本轮成功 %d 条, 队列剩 %d 条)",
                        e, len(done), queue.size())
            try:
                client.loop_stop()
                client.disconnect()
            except Exception:
                pass
            client = None
            time.sleep(RECONNECT)
            continue

        queue.ack(done)
        log.info("已上云 %d 条, 队列剩 %d 条", len(done), queue.size())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
