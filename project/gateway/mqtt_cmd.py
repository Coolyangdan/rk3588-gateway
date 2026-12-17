#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MQTT 下行命令解析与落库（纯函数，便于单测）。

主题：<prefix>/cmd/<slave_id>
载荷：{"control": 1} / {"level": 1} / {"point": "control", "value": 1}
只允许控制等级 0/1/2；命令写入 state.control_cmd，由 control 服务执行。
"""
import json
import time


def parse_topic(topic, prefix):
    prefix = str(prefix or "").strip("/")
    topic = str(topic or "").strip("/")
    head = prefix + "/cmd/"
    if not topic.startswith(head):
        return None
    sid = topic[len(head):].strip("/")
    if not sid or "/" in sid:
        return None
    return sid


def parse_payload(raw):
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            raise ValueError("payload 不是合法 JSON")
    else:
        data = raw
    if not isinstance(data, dict):
        raise ValueError("payload 必须是 JSON 对象")
    if "control" in data:
        value = data.get("control")
    elif "level" in data:
        value = data.get("level")
    elif str(data.get("point") or "") == "control" and "value" in data:
        value = data.get("value")
    else:
        raise ValueError("缺少 control/level")
    if isinstance(value, bool):
        raise ValueError("控制等级必须是整数")
    try:
        level = int(value)
    except (TypeError, ValueError):
        raise ValueError("控制等级必须是整数")
    if level not in (0, 1, 2):
        raise ValueError("控制等级只能是 0/1/2")
    return level


def build_command(topic, raw, prefix, allowed=None, now=None):
    sid = parse_topic(topic, prefix)
    if sid is None:
        raise ValueError("主题不是 <前缀>/cmd/<id>")
    if allowed is not None and sid not in allowed:
        raise ValueError("未启用的从机: %s" % sid)
    level = parse_payload(raw)
    ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now or time.time()))
    return {"slave_id": sid, "level": level, "ts": ts,
            "source": "mqtt", "topic": str(topic)}


def command_expired(cmd, now=None, max_age=30.0):
    if not isinstance(cmd, dict):
        return True
    try:
        ts = time.mktime(time.strptime(str(cmd.get("ts")), "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return True
    return (now or time.time()) - ts > max_age


def apply_command(cmd, state):
    """把命令合并进 state dict（原地修改，返回 cmd）。"""
    if not isinstance(state, dict):
        raise ValueError("state 必须是对象")
    sid = cmd.get("slave_id")
    if not sid:
        raise ValueError("缺少 slave_id")
    state.setdefault("control_cmd", {})[sid] = {
        "level": int(cmd.get("level")),
        "ts": cmd.get("ts"),
        "source": cmd.get("source") or "mqtt",
    }
    return cmd
