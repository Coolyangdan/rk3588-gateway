#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""板端 HMI 离屏自检：构造 10 个页面（8 页 + 锁屏 + PIN 弹窗）并截图，检查尺寸/文件大小。

在 Windows 上用 QT_QPA_FONTDIR 指向系统字体，避免 Qt 找不到字体导致空白图。
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(ROOT, "project", "gateway", "board_ui")
OUT = os.path.join(ROOT, "project", "gateway", "dist", "hmi-shots")


def main():
    if os.path.isdir(OUT):
        shutil.rmtree(OUT, ignore_errors=True)
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    if sys.platform.startswith("win"):
        win_fonts = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
        if os.path.isdir(win_fonts):
            env["QT_QPA_FONTDIR"] = win_fonts
    cmd = [sys.executable, "main.py", "--screenshot", OUT]
    proc = subprocess.run(cmd, cwd=UI, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=180)
    text = proc.stdout.decode("utf-8", "replace")
    print(text[-1500:])
    if proc.returncode != 0:
        print("FAIL board_ui exit=%d" % proc.returncode)
        return 1
    if "OK hmi_screenshots=10" not in text:
        print("FAIL screenshot marker missing")
        return 1
    files = sorted(f for f in os.listdir(OUT) if f.endswith(".png"))
    if len(files) != 10:
        print("FAIL png count=%d" % len(files))
        return 1
    for name in files:
        path = os.path.join(OUT, name)
        size = os.path.getsize(path)
        if size < 20000:
            print("FAIL %s size=%d" % (name, size))
            return 1
    sys.path.insert(0, UI)
    try:
        import main as hmi_main  # noqa: E402
        rows = hmi_main.system_service_rows(hmi_main.fixture_payload())
        names = [r["name"] for r in rows]
        states = [r["state"] for r in rows]
        with open(os.path.join(UI, "main.py"), encoding="utf-8") as fh:
            src = fh.read()
        ok = ("FRAME_W = 720" in src and "FRAME_H = 800" in src and
              "Qt.KeepAspectRatioByExpanding" in src and
              len(rows) == 4 and names == ["网关主控", "上行链路", "从机检测", "从机接入"] and
              states == ["运行中", "运行中", "运行中", "运行中"] and
              not any(re.search(r"[A-Za-z]", r["name"] + r["state"]) for r in rows) and
              hmi_main.service_name("unknown-unit") == "其他服务")
        if not ok:
            print("FAIL board_ui service_cn rows=%s" % rows)
            return 1
    except Exception as exc:  # noqa: BLE001
        print("FAIL board_ui service_cn %s" % exc)
        return 1
    print("OK board_ui screenshots=%d service_cn=%d out=%s" % (len(files), len(rows), OUT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
