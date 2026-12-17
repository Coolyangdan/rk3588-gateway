#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离屏单测: HMI 报警页批量勾选/确认/清除交互（不连真机、不弹窗）。

用法: QT_QPA_PLATFORM=offscreen python tools/test_hmi_alerts.py
成功输出: OK hmi_alerts checks=8 failed=0
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GW = ROOT / "project" / "gateway"
sys.path.insert(0, str(GW))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("GATEWAY_CONFIG", str(GW / "config.yaml"))

from PyQt5.QtWidgets import QApplication  # noqa: E402

from board_ui import main as ui  # noqa: E402

APP = QApplication.instance() or QApplication([])


class FakeMessageBox(object):
    Yes = 1
    No = 0

    @classmethod
    def question(cls, *args, **kwargs):
        return cls.Yes

    @classmethod
    def warning(cls, *args, **kwargs):
        return cls.Yes


ui.QMessageBox = FakeMessageBox


class FakeClient(object):
    def __init__(self):
        self.ack_calls = []
        self.clear_calls = []
        self.ack_result = {}

    def ack_alerts(self, ids):
        self.ack_calls.append(list(ids))
        return {"requested": len(ids), "acked": self.ack_result.get("acked", len(ids))}

    def clear_alerts(self, ids):
        self.clear_calls.append(list(ids))
        return {"requested": len(ids), "deleted": len(ids)}


class FakeHMI(object):
    def __init__(self):
        self.client = FakeClient()
        self.unlocked = True
        self.pin = {"enabled": False}
        self.banners = []
        self.refreshes = 0

    def _pin_enabled(self):
        return bool(self.pin.get("enabled"))

    def ask_pin(self):
        return True

    def refresh_now(self):
        self.refreshes += 1

    def show_banner(self, text, kind="warn"):
        self.banners.append((text, kind))


CHECKS = []


def check(name, cond):
    CHECKS.append((name, bool(cond)))


def payload(ids):
    return {"alerts": [
        {"id": i, "message": "报警%d" % i, "level": "L1",
         "ts": "2026-12-11T10:00:0%d" % (i % 10)}
        for i in ids
    ]}


def main():
    hmi = FakeHMI()
    page = ui.AlertsPage(hmi)
    page.update_data(payload([1, 2]))
    check("render.rows", len(page._boxes) == 2 and page._ids == [1, 2] and not page.selected_ids())
    check("render.disabled", not page.ack_btn.isEnabled()
          and not page.clear_btn.isEnabled() and page.count_label.text() == "已选 0")

    page._boxes[1].setChecked(True)
    check("select.one", page.selected_ids() == [1] and page.count_label.text() == "已选 1"
          and page.ack_btn.isEnabled() and page.clear_btn.isEnabled())

    page.select_all_btn.click()
    check("select.all", page.selected_ids() == [1, 2]
          and page.select_all_btn.text() == "取消全选" and page.count_label.text() == "已选 2")

    page.select_all_btn.click()
    check("select.none", page.selected_ids() == [] and page.select_all_btn.text() == "全选"
          and page.count_label.text() == "已选 0")

    page._boxes[1].setChecked(True)
    page._boxes[2].setChecked(True)
    page.update_data(payload([1, 3]))
    check("refresh.keep", page.selected_ids() == [1] and page._boxes[1].isChecked()
          and not page._boxes[3].isChecked() and len(page._boxes) == 2)

    page._boxes[3].setChecked(True)
    hmi.client.ack_result = {"acked": 2}
    page._batch_ack()
    check("ack.batch", hmi.client.ack_calls[-1] == [1, 3] and page.selected_ids() == []
          and hmi.banners[-1] == ("已确认 2 条报警", "ok") and hmi.refreshes >= 1)

    page.update_data(payload([3]))
    page._boxes[3].setChecked(True)
    page._batch_clear()
    check("clear.batch", hmi.client.clear_calls[-1] == [3] and page.selected_ids() == []
          and hmi.banners[-1] == ("已清除 1 条报警", "ok") and hmi.refreshes >= 2)

    now = ui.parse_ts_epoch("2026-12-11T12:00:00")
    check("fresh.new", ui.alert_is_fresh({"ts": "2026-12-11T11:59:30"}, now=now, max_age=600))
    check("fresh.old", not ui.alert_is_fresh({"ts": "2026-12-10T19:36:12"}, now=now, max_age=600))
    check("fresh.no_ts", ui.alert_is_fresh({}, now=now, max_age=600))
    check("fresh.zero", ui.alert_is_fresh({"ts": "2020-01-01T00:00:00"}, now=now, max_age=0))
    check("fresh.millis", ui.alert_is_fresh({"ts": "2026-12-11 11:59:59.123"}, now=now, max_age=600))
    check("fresh.garbage", ui.parse_ts_epoch("not-a-time") is None)

    failed = [name for name, ok in CHECKS if not ok]
    print("%d passed, %d failed" % (len(CHECKS) - len(failed), len(failed)))
    for name in failed:
        print("FAIL %s" % name)
    print("OK hmi_alerts checks=%d failed=%d" % (len(CHECKS), len(failed)))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
