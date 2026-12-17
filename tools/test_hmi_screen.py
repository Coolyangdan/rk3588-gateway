#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""board_ui/screen_power.py 宿主机单测（临时 sysfs 目录，不碰真背光）。

用法: python tools/test_hmi_screen.py
"""
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway", "board_ui"))

import screen_power as SP  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


def make_sysfs(tmp, values):
    for name, (cur, maximum) in values.items():
        d = os.path.join(tmp, name)
        os.makedirs(d)
        with open(os.path.join(d, "max_brightness"), "w") as f:
            f.write("%d\n" % maximum)
        with open(os.path.join(d, "brightness"), "w") as f:
            f.write("%d\n" % cur)


def read(path):
    with open(os.path.join(path, "brightness")) as f:
        return int(f.read().strip())


def main():
    tmp = tempfile.mkdtemp(prefix="gw-screen-")
    root = os.path.join(tmp, "backlight")
    os.makedirs(root)
    b0 = os.path.join(root, "backlight")
    b1 = os.path.join(root, "backlight1")
    make_sysfs(root, {"backlight": (78, 255), "backlight1": (255, 255)})

    state = SP.read_state(root)
    check("read.count", len(state) == 2, state)
    check("read.values", sorted(state.values()) == [78, 255], state)

    saved = SP.blank(root)
    check("blank.saved", saved.get(os.path.join(b0, "brightness")) == 78 and
          saved.get(os.path.join(b1, "brightness")) == 255, saved)
    check("blank.written", read(b0) == 0 and read(b1) == 0, (read(b0), read(b1)))

    SP.restore(saved)
    check("restore.values", read(b0) == 78 and read(b1) == 255, (read(b0), read(b1)))

    healed = SP.ensure_visible(root)
    check("ensure.noop", healed == 0 and read(b0) == 78, (healed, read(b0)))

    for name in ("backlight", "backlight1"):
        with open(os.path.join(root, name, "brightness"), "w") as f:
            f.write("0\n")
    healed = SP.ensure_visible(root)
    expected = int(255 * 0.6)
    check("ensure.heal", healed == 2 and read(b0) == expected and read(b1) == expected,
          (healed, read(b0), read(b1)))

    # 脏值 / 缺 max_brightness
    with open(os.path.join(b0, "brightness"), "w") as f:
        f.write("abc\n")
    check("dirty.skip", os.path.join(b0, "brightness") not in SP.read_state(root), "dirty read")
    with open(os.path.join(b0, "brightness"), "w") as f:
        f.write("0\n")
    os.remove(os.path.join(b0, "max_brightness"))
    SP.blank(root)
    healed = SP.ensure_visible(root)
    check("ensure.minimum", healed >= 1 and read(b0) >= 1, (healed, read(b0)))

    # 目录不存在：全部安全返回
    missing = os.path.join(tmp, "nope")
    check("missing.read", SP.read_state(missing) == {}, SP.read_state(missing))
    check("missing.blank", SP.blank(missing) == {}, SP.blank(missing))
    check("missing.ensure", SP.ensure_visible(missing) == 0, SP.ensure_visible(missing))

    # env 覆盖 root
    os.environ["GATEWAY_BACKLIGHT_DIR"] = root
    check("env.root", SP.brightness_paths() == sorted([os.path.join(b0, "brightness"),
                                                       os.path.join(b1, "brightness")]),
          SP.brightness_paths())
    os.environ.pop("GATEWAY_BACKLIGHT_DIR", None)

    shutil.rmtree(tmp, ignore_errors=True)
    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        print("FAILED: " + ", ".join(FAIL))
        return 1
    print("OK hmi_screen checks=%d failed=0" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
