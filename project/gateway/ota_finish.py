#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OTA 收尾进程：由 systemd-run 延迟启动，避免重启 gateway-web 掐断上传响应。"""
import os
import sys

sys.path.insert(0, "/opt/gateway")
sys.path.insert(0, "/opt/gateway/webui")

from webui import ota  # noqa: E402


def main():
    token = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        state = ota.read_state()
        if state.get("status") == "rolling_back":
            state = ota.finish_rollback(token)
        else:
            state = ota.finish(token)
        print("OTA_FINISH %s %s" % (state.get("status"), state.get("version")))
        return 0 if state.get("status") in ("healthy", "rolled_back") else 1
    except Exception as exc:  # noqa: BLE001
        print("OTA_FINISH_ERROR %s" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
