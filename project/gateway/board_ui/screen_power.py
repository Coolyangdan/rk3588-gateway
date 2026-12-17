#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""板端背光控制（HMI 熄屏/唤醒用，纯标准库）。

亮度节点: /sys/class/backlight/<name>/brightness
- read_state(): 读当前所有背光亮度
- blank(): 全部写 0，返回原状态
- restore(state): 写回原状态
- ensure_visible(): 仅当所有亮度都是 0（上次被 kill 等异常）时自愈到 max*ratio

root 可用 env GATEWAY_BACKLIGHT_DIR 覆盖，或调用时传入，便于宿主机自测。
所有写失败只告警，不抛异常：背光不可写时 HMI 退化为仅黑遮罩。
"""
import glob
import logging
import os

DEFAULT_ROOT = "/sys/class/backlight"
LOG = logging.getLogger("gateway.screen")


def _root(root=None):
    return root or os.environ.get("GATEWAY_BACKLIGHT_DIR") or DEFAULT_ROOT


def brightness_paths(root=None):
    return sorted(glob.glob(os.path.join(_root(root), "*", "brightness")))


def _read_int(path):
    try:
        with open(path, "r") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _write_int(path, value):
    try:
        with open(path, "w") as f:
            f.write("%d\n" % int(value))
        return True
    except (OSError, ValueError) as exc:
        LOG.warning("write backlight %s=%s failed: %s", path, value, exc)
        return False


def read_state(root=None):
    state = {}
    for path in brightness_paths(root):
        value = _read_int(path)
        if value is not None:
            state[path] = value
    return state


def blank(root=None):
    state = read_state(root)
    for path in state:
        _write_int(path, 0)
    return state


def restore(state):
    for path, value in (state or {}).items():
        _write_int(path, value)


def ensure_visible(root=None, ratio=0.6):
    """仅在全黑（异常退出遗留）时恢复；正常亮度不动。返回修复的路数。"""
    healed = 0
    for path in brightness_paths(root):
        current = _read_int(path)
        if current != 0:
            continue
        max_base = os.path.join(os.path.dirname(path), "max_brightness")
        maximum = _read_int(max_base) or 0
        target = max(1, int(maximum * ratio)) if maximum > 0 else 1
        if _write_int(path, target):
            healed += 1
    return healed
