#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RK3588 网关板端 HMI（PyQt5，800×1280 竖屏，触摸）。

正常模式：由 alientek 图形会话 autostart 拉起，通过 XWayland(xcb) 全屏显示，
数据只来自回环 127.0.0.1:8080 的 Web 服务。
自检模式：QT_QPA_PLATFORM=offscreen python3 main.py --screenshot DIR
"""
import argparse
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone

from PyQt5.QtCore import QEvent, QObject, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QFontDatabase, QImage, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDoubleSpinBox, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
    QSpinBox, QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from api_client import ApiClient  # noqa: E402
import screen_power as SP  # noqa: E402

W, H = 800, 1280
BG = "#0f1419"
PANEL = "#171e26"
PANEL2 = "#1d2632"
BORDER = "#232c37"
TEXT = "#e6edf3"
MUTED = "#8b98a5"
ACCENT = "#3fb950"
WARN = "#d29922"
DANGER = "#f85149"
BLUE = "#3b82f6"
SEVERITY_LABELS = {1: "低", 2: "中", 3: "高"}
SEVERITY_COLORS = {1: BLUE, 2: WARN, 3: DANGER}


def severity_of(item):
    """把服务端 severity（1/2/3 或 low/medium/high）归一成 1..3。

    兼容旧数据：只有 level 时，L2/2 视为高，其余视为中。
    """
    raw = (item or {}).get("severity")
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("low", "1"):
            return 1
        if text in ("medium", "2"):
            return 2
        if text in ("high", "3"):
            return 3
    try:
        value = int(raw)
        if value in (1, 2, 3):
            return value
    except (TypeError, ValueError):
        pass
    level = str((item or {}).get("level") or "").upper()
    return 3 if level in ("L2", "2") else 2


def _env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)) or 0)
    except (TypeError, ValueError):
        return default


# 空闲多少秒后熄屏（背光 0 + 黑遮罩）；0=关闭，可用 env 覆盖。
SCREEN_OFF_SECONDS = max(0, _env_int("GATEWAY_HMI_SCREEN_OFF", 120))
# 只有这么多秒内的高危报警才弹窗；历史报警只在列表里显示，避免刷屏。0=不限制。
ALARM_POPUP_MAX_AGE = max(0, _env_int("GATEWAY_HMI_ALARM_MAX_AGE", 600))


def parse_ts_epoch(value):
    """服务端 ISO/MySQL 时间（UTC，可带 Z 或毫秒）→ epoch 秒；解析失败返回 None。"""
    text = str(value or "").strip().replace(" ", "T").rstrip("Z")
    if not text:
        return None
    if "." in text:
        text = text.split(".", 1)[0]
    try:
        parsed = datetime.strptime(text, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc).timestamp()


def alert_is_fresh(item, now=None, max_age=None):
    """高危及时弹窗判定：ts 在 max_age 秒内；无 ts/无法解析时按“新”处理。"""
    if max_age is None:
        max_age = ALARM_POPUP_MAX_AGE
    if max_age <= 0:
        return True
    ts = parse_ts_epoch((item or {}).get("ts"))
    if ts is None:
        return True
    return (time.time() if now is None else now) - ts <= max_age


def _local_hms(iso):
    """UTC ISO 时间（如 2026-12-11T00:00:00Z）→ 本地 HH:MM:SS；解析失败返回 None。"""
    try:
        text = str(iso or "").strip().rstrip("Z")
        if not text:
            return None
        dt = datetime.strptime(text, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%H:%M:%S")
    except (TypeError, ValueError):
        return None

APP_STYLE = """
QWidget { background: @BG@; color: @TEXT@; font-size: 22px; }
QFrame#card { background: @PANEL@; border: 1px solid @BORDER@; border-radius: 14px; }
QLabel { background: transparent; }
QLabel#muted { color: @MUTED@; }
QLabel#title { font-size: 28px; font-weight: 700; }
QLabel#kpi { font-size: 40px; font-weight: 700; }
QLabel#kpiLabel { color: @MUTED@; font-size: 18px; }
QLabel#h1 { font-size: 30px; font-weight: 700; }
QPushButton { background: @PANEL@; border: 1px solid @BORDER@; border-radius: 12px;
              padding: 14px 18px; min-height: 40px; font-size: 22px; }
QPushButton:pressed { background: #2a3645; }
QPushButton:checked { background: #1f6feb; border-color: #1f6feb; color: white; }
QPushButton#primary { background: #238636; border-color: #238636; color: white; font-weight: 600; }
QPushButton#danger { background: #3a1214; border-color: #f85149; color: #f85149; font-weight: 600; }
QPushButton#primary:disabled, QPushButton#danger:disabled { background: @PANEL@; border-color: @BORDER@; color: @MUTED@; }
QPushButton#nav { border: none; border-radius: 0; min-height: 92px; font-size: 20px; color: @MUTED@; }
QPushButton#nav:checked { color: white; border-top: 4px solid #1f6feb; background: @PANEL2@; }
QPushButton#back { min-width: 96px; }
QLineEdit, QSpinBox, QDoubleSpinBox { background: @BG@; border: 1px solid @BORDER@;
              border-radius: 10px; padding: 10px; min-height: 48px; font-size: 22px; color: @TEXT@; }
QCheckBox { font-size: 22px; spacing: 12px; min-height: 56px; }
QCheckBox::indicator { width: 34px; height: 34px; border: 2px solid @BORDER@; border-radius: 8px; background: @BG@; }
QCheckBox::indicator:checked { background: #1f6feb; border-color: #1f6feb; }
QScrollArea { border: none; }
QTableWidget { background: @PANEL2@; border: 1px solid @BORDER@; border-radius: 10px; gridline-color: @MUTED@; font-size: 19px; }
QHeaderView::section { background: @PANEL2@; color: @MUTED@; border: none; padding: 10px; font-size: 18px; }
"""
for _token, _value in (("@BG@", BG), ("@PANEL2@", PANEL2), ("@PANEL@", PANEL),
                       ("@BORDER@", BORDER), ("@TEXT@", TEXT), ("@MUTED@", MUTED)):
    APP_STYLE = APP_STYLE.replace(_token, _value)


def label(text, size=None, color=None, bold=False, name=None):
    lab = QLabel(text)
    if name:
        lab.setObjectName(name)
    if size:
        f = lab.font()
        f.setPointSize(size)
        f.setBold(bold)
        lab.setFont(f)
    if color:
        lab.setStyleSheet("color: %s;" % color)
    return lab


def clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        child = item.layout()
        if widget is not None:
            widget.deleteLater()
        elif child is not None:
            clear_layout(child)


def card():
    frame = QFrame()
    frame.setObjectName("card")
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(20, 18, 20, 18)
    lay.setSpacing(8)
    return frame, lay


def fmt(value, suffix="", digits=1):
    if value is None:
        return "--"
    try:
        return ("%." + str(digits) + "f%s") % (float(value), suffix)
    except (TypeError, ValueError):
        return str(value)


def dur(seconds):
    sec = int(seconds or 0)
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return "%d 天 %d 小时" % (days, hours)
    if hours:
        return "%d 小时 %d 分" % (hours, minutes)
    return "%d 分钟" % minutes


def pct(value):
    if value is None:
        return "--"
    try:
        return "%d%%" % int(round(float(value)))
    except (TypeError, ValueError):
        return "--"


def conn_of(item):
    """从机连接状态：online / unreachable（兼容旧 payload 的 online 字段）。"""
    if not isinstance(item, dict):
        return "unreachable"
    return item.get("connection") or ("online" if item.get("online") else "unreachable")


def conn_text(item):
    return "在线" if conn_of(item) == "online" else "未接入"


def gb(value):
    try:
        return "%.2f GB" % (float(value) / 1073741824.0)
    except (TypeError, ValueError):
        return "--"


SERVICE_NAMES = {
    "gateway-control": "网关主控",
    "gateway-uplink": "上行链路",
    "gateway-detect": "从机检测",
    "gateway-mqtt-ingest": "从机接入",
    "gateway-web": "网页服务",
    "gateway-health": "健康巡检",
    "mysql": "数据库",
    "mosquitto": "消息服务",
    "strongswan": "组网服务",
}


def service_name(unit):
    """板端只显示中文：已知 unit 映射，未知也绝不回退英文。"""
    return SERVICE_NAMES.get(str(unit or ""), "其他服务")


def service_state(active):
    return {
        "active": "运行中",
        "activating": "启动中",
        "inactive": "已停止",
        "failed": "异常",
        "deactivating": "停止中",
    }.get(str(active or "").lower(), "未知")


def system_service_rows(data):
    """系统页服务行（纯函数，供离屏自测断言）：名称/状态均为中文。"""
    rows = []
    for unit in (data or {}).get("services") or []:
        active = str(unit.get("active") or "unknown").lower()
        rows.append({"name": unit.get("name") or service_name(unit.get("unit")),
                     "state": service_state(active), "active": active})
    return rows


class RingGauge(QWidget):
    """CPU/内存/存储环形进度图：环内百分比，环下补充文字。"""

    def __init__(self, title, parent=None):
        QWidget.__init__(self, parent)
        self.title = title
        self.value = None
        self.detail = ""
        self.setFixedHeight(132)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_value(self, value, detail=""):
        self.value = value
        self.detail = detail or ""
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        width, height = self.width(), self.height()
        cx = width / 2.0
        font = painter.font()
        font.setPixelSize(14)
        painter.setFont(font)
        painter.setPen(QColor(MUTED))
        painter.drawText(QRectF(0, 2, width, 22), Qt.AlignCenter, self.title)
        radius = min(38.0, max(24.0, (height - 52) / 2.0), width / 6.0)
        center_y = 28.0 + radius
        arc = QRectF(cx - radius, center_y - radius, radius * 2, radius * 2)
        pen = QPen(QColor(BORDER), 10)
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        painter.drawArc(arc, 0, 360 * 16)
        value = None
        try:
            value = max(0.0, min(100.0, float(self.value)))
        except (TypeError, ValueError):
            value = None
        if value is not None:
            color = ACCENT if value < 70 else (WARN if value < 90 else DANGER)
            pen = QPen(QColor(color), 10)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            painter.drawArc(arc, 90 * 16, int(-value * 3.6 * 16))
        font.setPixelSize(max(16, int(radius * 0.62)))
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(TEXT))
        painter.drawText(QRectF(0, center_y - radius, width, radius * 2), Qt.AlignCenter, pct(self.value))
        font.setPixelSize(13)
        font.setBold(False)
        painter.setFont(font)
        painter.setPen(QColor(MUTED))
        painter.drawText(QRectF(0, height - 22, width, 20), Qt.AlignCenter, self.detail)


class TempBars(QWidget):
    """从机温度柱状图：名称 + 温度条 + 温度/压力 + 连接状态。"""

    def __init__(self, parent=None):
        QWidget.__init__(self, parent)
        self.items = []
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(24)

    def set_data(self, items):
        self.items = list(items or [])
        self.setFixedHeight(max(24, 10 + 36 * len(self.items)))
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        font = painter.font()
        font.setPixelSize(14)
        painter.setFont(font)
        if not self.items:
            painter.setPen(QColor(MUTED))
            painter.drawText(QRectF(0, 2, self.width(), 22), Qt.AlignLeft | Qt.AlignVCenter,
                             "尚未配置从机")
            return
        for index, item in enumerate(self.items):
            y = 5 + index * 36
            online = conn_of(item) == "online"
            temp = item.get("temperature")
            pressure = item.get("pressure")
            font.setBold(online)
            painter.setFont(font)
            painter.setPen(QColor(TEXT if online else MUTED))
            painter.drawText(QRectF(0, y, 120, 26), Qt.AlignLeft | Qt.AlignVCenter,
                             item.get("name") or item.get("id") or "-")
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(PANEL2))
            painter.drawRoundedRect(QRectF(126, y + 8, 360, 10), 5, 5)
            value = None
            try:
                value = max(0.0, min(100.0, float(temp)))
            except (TypeError, ValueError):
                value = None
            if online and value is not None:
                color = ACCENT if value < 60 else (WARN if value < 80 else DANGER)
                painter.setBrush(QColor(color))
                painter.drawRoundedRect(QRectF(126, y + 8, 360 * value / 100.0, 10), 5, 5)
            font.setBold(False)
            painter.setFont(font)
            painter.setPen(QColor(TEXT if online else MUTED))
            detail = "%s · %s" % (fmt(temp, "°C"), fmt(pressure, " kPa"))
            painter.drawText(QRectF(482, y, 138, 26), Qt.AlignRight | Qt.AlignVCenter, detail)
            painter.setPen(QColor(ACCENT if online else WARN))
            painter.drawText(QRectF(632, y, 90, 26), Qt.AlignRight | Qt.AlignVCenter,
                             conn_text(item))


class SeverityPie(QWidget):
    """未确认报警按高/中/低画环形饼图，右侧图例。"""

    COLORS = {3: DANGER, 2: WARN, 1: BLUE}
    NAMES = {3: "高", 2: "中", 1: "低"}

    def __init__(self, parent=None):
        QWidget.__init__(self, parent)
        self.alerts = []
        self.setFixedHeight(132)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_data(self, alerts):
        self.alerts = list(alerts or [])
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        counts = {1: 0, 2: 0, 3: 0}
        for item in self.alerts:
            counts[severity_of(item)] += 1
        total = sum(counts.values())
        rect = QRectF(4, 8, 100, 100)
        if total:
            start = 90 * 16
            painter.setPen(Qt.NoPen)
            for sev in (3, 2, 1):
                n = counts[sev]
                if not n:
                    continue
                span = int(-360 * 16 * n / total)
                painter.setBrush(QColor(self.COLORS[sev]))
                painter.drawPie(rect, start, span)
                start += span
            painter.setBrush(QColor(PANEL))
            painter.drawEllipse(QRectF(30, 34, 48, 48))
        else:
            pen = QPen(QColor(BORDER), 14)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QRectF(11, 15, 86, 86))
        font = painter.font()
        font.setPixelSize(24)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(TEXT))
        painter.drawText(QRectF(4, 32, 100, 52), Qt.AlignCenter, str(total))
        font.setPixelSize(14)
        font.setBold(False)
        painter.setFont(font)
        y = 14
        for sev in (3, 2, 1):
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(self.COLORS[sev]))
            painter.drawEllipse(QRectF(132, y + 6, 10, 10))
            painter.setPen(QColor(TEXT))
            painter.drawText(QRectF(152, y, 120, 24), Qt.AlignLeft | Qt.AlignVCenter,
                             "%s %d" % (self.NAMES[sev], counts[sev]))
            y += 30
        painter.setPen(QColor(MUTED))
        painter.drawText(QRectF(132, 106, 220, 22), Qt.AlignLeft | Qt.AlignVCenter,
                         "共 %d 条未确认" % total)


def scroll_page():
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    body = QWidget()
    lay = QVBoxLayout(body)
    lay.setContentsMargins(18, 14, 18, 18)
    lay.setSpacing(12)
    area.setWidget(body)
    return area, body, lay


class Page(QWidget):
    def __init__(self, hmi, title):
        QWidget.__init__(self)
        self.hmi = hmi
        self.title = title
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.area, self.body, self.lay = scroll_page()
        outer.addWidget(self.area)

    def update_data(self, data):
        pass


class OverviewPage(Page):
    def __init__(self, hmi):
        Page.__init__(self, hmi, "总览")
        top = QHBoxLayout()
        self.host_kpi_card, lay = card()
        self.host_state = label("--", name="kpi")
        lay.addWidget(label("网关主机", name="kpiLabel"))
        lay.addWidget(self.host_state)
        self.host_sub = label("--")
        self.host_sub.setStyleSheet("color: %s; font-size: 11pt;" % MUTED)
        lay.addWidget(self.host_sub)
        self.slave_kpi_card, lay = card()
        self.slave_value = label("--", name="kpi")
        lay.addWidget(label("从机", name="kpiLabel"))
        lay.addWidget(self.slave_value)
        self.slave_sub = label("--")
        self.slave_sub.setStyleSheet("color: %s; font-size: 11pt;" % MUTED)
        lay.addWidget(self.slave_sub)
        self.alarm_card, lay = card()
        self.alarm_value = label("--", name="kpi")
        lay.addWidget(label("未确认报警", name="kpiLabel"))
        lay.addWidget(self.alarm_value)
        # 三张 KPI 卡等宽：忽略内容 sizeHint，否则主机名/运行时长会把第三张挤出 800px 屏。
        for kpi in (self.host_kpi_card, self.slave_kpi_card, self.alarm_card):
            kpi.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            kpi.setMinimumWidth(0)
        self.host_sub.setWordWrap(True)
        self.slave_sub.setWordWrap(True)
        top.addWidget(self.host_kpi_card, 1)
        top.addWidget(self.slave_kpi_card, 1)
        top.addWidget(self.alarm_card, 1)
        self.lay.addLayout(top)

        self.device_card, lay = card()
        lay.addWidget(label("网关", name="muted"))
        self.device_value = label("--")
        lay.addWidget(self.device_value)
        self.health_value = label("--", name="muted")
        lay.addWidget(self.health_value)
        self.lay.addWidget(self.device_card)

        self.res_card, lay = card()
        lay.addWidget(label("主机资源", name="h1"))
        gauge_row = QHBoxLayout()
        gauge_row.setSpacing(8)
        self.gauge_cpu = RingGauge("CPU")
        self.gauge_mem = RingGauge("内存")
        self.gauge_disk = RingGauge("存储")
        for gauge in (self.gauge_cpu, self.gauge_mem, self.gauge_disk):
            gauge_row.addWidget(gauge, 1)
        lay.addLayout(gauge_row)
        self.res_sub = label("--")
        self.res_sub.setStyleSheet("color: %s; font-size: 11pt;" % MUTED)
        lay.addWidget(self.res_sub)
        self.lay.addWidget(self.res_card)

        self.slave_card, self.slave_lay = card()
        self.slave_title = label("从机", name="h1")
        self.slave_lay.addWidget(self.slave_title)
        self.temp_bars = TempBars()
        self.slave_lay.addWidget(self.temp_bars)
        self.lay.addWidget(self.slave_card)

        self.alert_card, self.alert_lay = card()
        self.alert_lay.addWidget(label("最近报警", name="h1"))
        self.sev_pie = SeverityPie()
        self.alert_lay.addWidget(self.sev_pie)
        self.alert_rows = QVBoxLayout()
        self.alert_lay.addLayout(self.alert_rows)
        self.lay.addWidget(self.alert_card)
        self.lay.addStretch(1)

    def update_data(self, data):
        slaves = data.get("slaves") or []
        online = [s for s in slaves if conn_of(s) == "online"]
        alerts = data.get("alerts") or []
        host = data.get("host") or {}
        host_ok = bool(host.get("hostname"))
        self.host_state.setText("在线" if host_ok else "未识别")
        self.host_state.setStyleSheet("color: %s;" % (ACCENT if host_ok else WARN))
        self.host_sub.setText(host.get("hostname") or "--")
        total = len(slaves)
        missing = total - len(online)
        self.slave_value.setText("%d/%d" % (len(online), total))
        if not total:
            self.slave_sub.setText("尚未配置从机")
        elif missing:
            self.slave_sub.setText("%d 台未接入" % missing)
        else:
            self.slave_sub.setText("全部接入")
        self.alarm_value.setText(str(len(alerts)))
        self.alarm_value.setStyleSheet("color: %s;" % (DANGER if alerts else ACCENT))
        device = data.get("device") or {}
        self.device_value.setText("%s · %s" % (device.get("id") or "--", device.get("site") or "--"))
        db = data.get("db") or {}
        self.health_value.setText("数据库 %s · 采集服务 %d 个" % (
            "正常" if db.get("ok") else "不可用", len(data.get("services") or [])))

        cpu = (host.get("cpu") or {}).get("percent")
        memory = host.get("memory") or {}
        disk = host.get("disk") or {}
        load = host.get("loadavg") or []
        load_text = fmt(load[0], "", 2) if load else "--"
        self.gauge_cpu.set_value(cpu, "%s 核 · 负载 %s" % (host.get("cpu_count") or "--", load_text))
        self.gauge_mem.set_value(memory.get("used_percent"),
                                 "%s / %s" % (gb(memory.get("used_bytes")), gb(memory.get("total_bytes"))))
        self.gauge_disk.set_value(disk.get("used_percent"),
                                  "%s / %s" % (gb(disk.get("used_bytes")), gb(disk.get("total_bytes"))))
        self.res_sub.setText("负载 %s · 运行 %s · 内核 %s" % (
            load_text, dur(host.get("uptime_seconds")), host.get("kernel") or "--"))

        self.slave_title.setText("从机（在线 %d / %d）" % (len(online), total))
        self.temp_bars.set_data(slaves[:3])

        self.sev_pie.set_data(alerts)
        clear_layout(self.alert_rows)
        if not alerts:
            self.alert_rows.addWidget(label("暂无未确认报警", name="muted"))
        for item in alerts[:3]:
            row = QHBoxLayout()
            sev = severity_of(item)
            row.addWidget(label(SEVERITY_LABELS[sev], color=SEVERITY_COLORS[sev], bold=True))
            row.addWidget(label(item.get("message") or item.get("rule_name") or "-"), 3)
            row.addWidget(label(str(item.get("ts") or "")[5:19], color=MUTED), 2)
            self.alert_rows.addLayout(row)


class SlavesPage(Page):
    def __init__(self, hmi):
        Page.__init__(self, hmi, "从机")
        self.lay.addWidget(label("从机列表", name="h1"))
        self.list_lay = QVBoxLayout()
        self.lay.addLayout(self.list_lay)
        self.lay.addStretch(1)

    def update_data(self, data):
        clear_layout(self.list_lay)
        slaves = data.get("slaves") or []
        if not slaves:
            self.list_lay.addWidget(label("尚未配置从机", name="muted"))
            return
        for item in slaves:
            frame = QFrame()
            frame.setObjectName("card")
            outer = QHBoxLayout(frame)
            outer.setContentsMargins(18, 14, 18, 14)
            left = QVBoxLayout()
            left.addWidget(label(item.get("name") or item.get("id"), bold=True))
            left.addWidget(label("%s · %s:%s · unit %s" % (
                item.get("mode", "-"), item.get("host") or item.get("device") or "-",
                item.get("port") or item.get("baudrate") or "-", item.get("unit_id")),
                color=MUTED))
            outer.addLayout(left, 3)
            mid = QVBoxLayout()
            mid.addWidget(label(fmt(item.get("temperature"), "°C"), bold=True))
            mid.addWidget(label(fmt(item.get("pressure"), " kPa"), color=MUTED))
            outer.addLayout(mid, 2)
            is_online = conn_of(item) == "online"
            state = label(conn_text(item), color=ACCENT if is_online else WARN, bold=True)
            if not is_online and item.get("last_ts"):
                state.setToolTip("最后在线 %s" % item.get("last_ts"))
            outer.addWidget(state)
            btn = QPushButton("详情")
            btn.setObjectName("back")
            btn.setMinimumHeight(64)
            sid = item.get("id")
            btn.clicked.connect(lambda _=False, s=sid, it=item: self.hmi.open_slave(s, it))
            outer.addWidget(btn)
            self.list_lay.addWidget(frame)


class SlaveDetailPage(Page):
    def __init__(self, hmi):
        Page.__init__(self, hmi, "从机详情")
        bar = QHBoxLayout()
        back = QPushButton("返回")
        back.setObjectName("back")
        back.clicked.connect(self.hmi.go_slaves)
        bar.addWidget(back)
        self.head = label("--", name="h1")
        bar.addWidget(self.head, 1)
        self.state = label("--", color=MUTED)
        bar.addWidget(self.state)
        self.lay.addLayout(bar)

        kpis = QHBoxLayout()
        self.temp_card, lay = card()
        self.temp_value = label("--", name="kpi")
        lay.addWidget(label("温度", name="kpiLabel"))
        lay.addWidget(self.temp_value)
        self.press_card, lay = card()
        self.press_value = label("--", name="kpi")
        lay.addWidget(label("压力", name="kpiLabel"))
        lay.addWidget(self.press_value)
        kpis.addWidget(self.temp_card, 1)
        kpis.addWidget(self.press_card, 1)
        self.lay.addLayout(kpis)

        info_card, lay = card()
        self.info = label("--", color=MUTED)
        lay.addWidget(self.info)
        self.alarms = label("--")
        lay.addWidget(self.alarms)
        self.lay.addWidget(info_card)

        self.lay.addWidget(label("最近历史", name="h1"))
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["时间", "温度(°C)", "压力(kPa)"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setMinimumHeight(420)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.lay.addWidget(self.table)
        self.lay.addStretch(1)
        self.slave = None

    def show_slave(self, slave, history=None):
        self.slave = slave
        self.head.setText(slave.get("name") or slave.get("id") or "--")
        online = conn_of(slave) == "online"
        self.state.setText(conn_text(slave))
        self.state.setStyleSheet("color: %s;" % (ACCENT if online else WARN))
        self.temp_value.setText(fmt(slave.get("temperature"), "°C"))
        self.press_value.setText(fmt(slave.get("pressure"), " kPa"))
        last_ts = slave.get("last_ts")
        if online:
            tail = "在线"
        elif last_ts:
            tail = "未接入 · 最后在线 %s" % last_ts
        else:
            tail = "未接入 · 从未成功接入"
        self.info.setText("%s · %s:%s · unit %s · %s" % (
            slave.get("mode", "-"), slave.get("host") or slave.get("device") or "-",
            slave.get("port") or slave.get("baudrate") or "-", slave.get("unit_id"),
            tail))
        alarms = slave.get("alarms") or []
        self.alarms.setText("报警: " + (", ".join(alarms) if alarms else "无"))
        self.table.setRowCount(0)
        for row in (history or [])[:20]:
            r = self.table.rowCount()
            self.table.insertRow(r)
            self.table.setRowHeight(r, 52)
            ts = str(row.get("ts") or "")[5:19]
            self.table.setItem(r, 0, QTableWidgetItem(ts))
            self.table.setItem(r, 1, QTableWidgetItem(fmt(row.get("temperature"), "", 1)))
            self.table.setItem(r, 2, QTableWidgetItem(fmt(row.get("pressure"), "", 1)))


class AlertsPage(Page):
    def __init__(self, hmi):
        Page.__init__(self, hmi, "报警")
        self._ids = []
        self._selected = set()
        self._boxes = {}
        self._busy = False
        head = QHBoxLayout()
        head.addWidget(label("未确认报警", name="h1"), 1)
        self.count_label = label("已选 0", color=MUTED)
        head.addWidget(self.count_label)
        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.setCheckable(True)
        self.select_all_btn.setMinimumHeight(48)
        self.select_all_btn.clicked.connect(self._toggle_all)
        head.addWidget(self.select_all_btn)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self.hmi.refresh_now)
        head.addWidget(refresh)
        self.lay.addLayout(head)
        actions = QHBoxLayout()
        self.ack_btn = QPushButton("确认选中")
        self.ack_btn.setObjectName("primary")
        self.ack_btn.setMinimumHeight(64)
        self.ack_btn.clicked.connect(self._batch_ack)
        actions.addWidget(self.ack_btn, 1)
        self.clear_btn = QPushButton("清除选中")
        self.clear_btn.setObjectName("danger")
        self.clear_btn.setMinimumHeight(64)
        self.clear_btn.clicked.connect(self._batch_clear)
        actions.addWidget(self.clear_btn, 1)
        self.lay.addLayout(actions)
        self.list_lay = QVBoxLayout()
        self.lay.addLayout(self.list_lay)
        self.lay.addStretch(1)
        self._refresh_actions()

    def has_selection(self):
        return bool(self.selected_ids())

    def selected_ids(self):
        return [aid for aid in self._ids if aid in self._selected]

    def _refresh_actions(self):
        n = len(self.selected_ids())
        self.count_label.setText("已选 %d" % n)
        for btn in (self.ack_btn, self.clear_btn):
            btn.setEnabled(n > 0 and not self._busy)
        all_selected = bool(self._ids) and n == len(self._ids)
        self.select_all_btn.setChecked(all_selected)
        self.select_all_btn.setText("取消全选" if all_selected else "全选")

    def _set_busy(self, busy):
        self._busy = busy
        self._refresh_actions()

    def _toggle(self, alert_id, checked):
        if checked:
            self._selected.add(alert_id)
        else:
            self._selected.discard(alert_id)
        self._refresh_actions()

    def _toggle_all(self):
        if self.select_all_btn.isChecked():
            self._selected = set(self._ids)
        else:
            self._selected.clear()
        for aid, box in self._boxes.items():
            box.blockSignals(True)
            box.setChecked(aid in self._selected)
            box.blockSignals(False)
        self._refresh_actions()

    def _pin_gate(self):
        if self.hmi._pin_enabled() and not self.hmi.unlocked:
            return self.hmi.ask_pin()
        return True

    def _batch_ack(self):
        ids = self.selected_ids()
        if not ids or self._busy:
            return
        if not self._pin_gate():
            return
        if QMessageBox.question(
                self, "确认报警", "确认已选 %d 条报警？" % len(ids)) != QMessageBox.Yes:
            return
        self._set_busy(True)
        try:
            result = self.hmi.client.ack_alerts(ids) or {}
        except Exception as exc:
            self._set_busy(False)
            self.hmi.show_banner("确认报警失败：%s" % exc, "warn")
            return
        acked = int(result.get("acked", 0))
        self._selected.clear()
        self._set_busy(False)
        self.hmi.refresh_now()
        self.hmi.show_banner("已确认 %d 条报警" % acked, "ok")

    def _batch_clear(self):
        ids = self.selected_ids()
        if not ids or self._busy:
            return
        if not self._pin_gate():
            return
        ret = QMessageBox.warning(
            self, "清除报警", "清除后不可恢复，确定清除选中的 %d 条报警？" % len(ids),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ret != QMessageBox.Yes:
            return
        self._set_busy(True)
        try:
            result = self.hmi.client.clear_alerts(ids) or {}
        except Exception as exc:
            self._set_busy(False)
            self.hmi.show_banner("清除报警失败：%s" % exc, "warn")
            return
        deleted = int(result.get("deleted", 0))
        self._selected.clear()
        self._set_busy(False)
        self.hmi.refresh_now()
        self.hmi.show_banner("已清除 %d 条报警" % deleted, "ok")

    def update_data(self, data):
        clear_layout(self.list_lay)
        self._boxes = {}
        alerts = data.get("alerts") or []
        ids = []
        for item in alerts:
            try:
                ids.append(int(item.get("id")))
            except (TypeError, ValueError):
                continue
        self._ids = ids
        self._selected = set(aid for aid in self._selected if aid in ids)
        if not alerts:
            self.list_lay.addWidget(label("暂无未确认报警", name="muted"))
            self._refresh_actions()
            return
        for item in alerts:
            frame = QFrame()
            frame.setObjectName("card")
            frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            row = QHBoxLayout(frame)
            row.setContentsMargins(16, 12, 16, 12)
            aid = item.get("id")
            box = QCheckBox()
            box.setFixedWidth(60)
            try:
                aid_int = int(aid)
                box.setChecked(aid_int in self._selected)
                box.stateChanged.connect(
                    lambda state, i=aid_int: self._toggle(i, bool(state)))
                self._boxes[aid_int] = box
            except (TypeError, ValueError):
                box.setEnabled(False)
            row.addWidget(box)
            sev = severity_of(item)
            sev_label = label(SEVERITY_LABELS[sev], color=SEVERITY_COLORS[sev], bold=True)
            sev_label.setFixedWidth(56)
            row.addWidget(sev_label)
            col = QVBoxLayout()
            msg = label(item.get("message") or item.get("rule_name") or "-", bold=True)
            msg.setWordWrap(True)
            msg.setMinimumWidth(1)
            col.addWidget(msg)
            level = str(item.get("level") or "")
            control = "停机" if level in ("L2", "2") else ("报警" if level in ("L1", "1") else "")
            sub = label(("%s · " % control if control else "") + str(item.get("ts") or "")[5:19], color=MUTED)
            sub.setWordWrap(True)
            sub.setMinimumWidth(1)
            col.addWidget(sub)
            row.addLayout(col, 3)
            btn = QPushButton("确认")
            btn.setMinimumHeight(64)
            btn.clicked.connect(lambda _=False, i=aid: self.hmi.ack_alert(i))
            row.addWidget(btn)
            self.list_lay.addWidget(frame)
        self._refresh_actions()


class SettingsPage(Page):
    def __init__(self, hmi):
        Page.__init__(self, hmi, "设置")
        self.lay.addWidget(label("板端可改设置", name="h1"))
        self.lay.addWidget(label("仅以下字段允许在触摸屏修改，其余配置请在服务端页面调整。", name="muted"))
        self.form_card, form = card()
        self.poll = QDoubleSpinBox()
        self.poll.setRange(0.2, 60.0)
        self.poll.setSingleStep(0.5)
        self.poll.setDecimals(1)
        self.temp_high = QSpinBox()
        self.temp_high.setRange(0, 200)
        self.ng_window = QSpinBox()
        self.ng_window.setRange(1, 20)
        self.detect = QCheckBox("启用 AI 检测")
        self.camera = QCheckBox("启用相机采集")
        self.conf = QDoubleSpinBox()
        self.conf.setRange(0.05, 0.95)
        self.conf.setSingleStep(0.05)
        self.conf.setDecimals(2)
        self._form(form, "轮询间隔（秒）", self.poll)
        self._form(form, "高温报警阈值（°C）", self.temp_high)
        self._form(form, "连续 NG 窗口", self.ng_window)
        self._form(form, "检测置信度阈值", self.conf)
        form.addWidget(self.detect)
        form.addWidget(self.camera)
        self.lay.addWidget(self.form_card)
        self.save = QPushButton("保存设置")
        self.save.setObjectName("primary")
        self.save.setMinimumHeight(72)
        self.save.clicked.connect(self.save_settings)
        self.lay.addWidget(self.save)
        self.message = label("", name="muted")
        self.message.setWordWrap(True)
        self.lay.addWidget(self.message)
        self.lay.addStretch(1)
        self.loaded = False

    def _form(self, layout, text, widget):
        row = QHBoxLayout()
        row.addWidget(label(text), 2)
        row.addWidget(widget, 1)
        layout.addLayout(row)
        layout.addSpacing(8)

    @staticmethod
    def _flag(value, default=True):
        if isinstance(value, str):
            return value.strip().lower() not in ("", "0", "false", "no", "off")
        return bool(value) if value is not None else bool(default)

    def load(self, data):
        cfg = (data or {}).get("config") or {}
        modbus = cfg.get("modbus") or {}
        detect = cfg.get("detect") or {}
        rules = cfg.get("rules") or []
        self.poll.setValue(float(modbus.get("poll_interval") or 1.0))
        high = 60
        window = 3
        for rule in rules:
            if rule.get("type") == "threshold" and rule.get("register") == "temperature":
                try:
                    high = int(float(rule.get("value")))
                except (TypeError, ValueError):
                    pass
            if rule.get("type") == "ng_consecutive":
                try:
                    window = int(rule.get("window") or 3)
                except (TypeError, ValueError):
                    pass
        self.temp_high.setValue(high)
        self.ng_window.setValue(window)
        self.detect.setChecked(self._flag(detect.get("enabled"), True))
        self.camera.setChecked(self._flag(detect.get("camera_enabled"), True))
        source = str(detect.get("source") or "image").lower()
        self.camera.setEnabled(source == "camera")
        self.camera.setToolTip("" if source == "camera" else "仅相机模式生效")
        self.conf.setValue(float(detect.get("conf_thres") or 0.5))
        self.loaded = True

    def update_data(self, data):
        if not self.loaded:
            self.load(data)

    def save_settings(self):
        settings = {
            "poll_interval": float(self.poll.value()),
            "temperature_high": int(self.temp_high.value()),
            "ng_window": int(self.ng_window.value()),
            "detect_enabled": bool(self.detect.isChecked()),
            "camera_enabled": bool(self.camera.isChecked()),
            "conf_thres": float(self.conf.value()),
        }
        try:
            self.hmi.client.save_settings(settings)
            self.message.setStyleSheet("color: %s;" % ACCENT)
            self.message.setText("已保存并应用。")
            self.hmi.refresh_now()
        except Exception as exc:
            self.message.setStyleSheet("color: %s;" % DANGER)
            self.message.setText("保存失败：%s" % exc)


class SystemPage(Page):
    def __init__(self, hmi):
        Page.__init__(self, hmi, "系统")
        self.lay.addWidget(label("设备与系统", name="h1"))
        self.device_card, lay = card()
        self.device = label("--")
        lay.addWidget(self.device)
        self.site = label("--", color=MUTED)
        lay.addWidget(self.site)
        self.lay.addWidget(self.device_card)

        self.service_card, self.service_lay = card()
        self.lay.addWidget(self.service_card)
        self.db_card, lay = card()
        self.db_value = label("--")
        lay.addWidget(self.db_value)
        self.lay.addWidget(self.db_card)

        btn_row = QHBoxLayout()
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self.hmi.refresh_now)
        btn_row.addWidget(refresh)
        btn_row.addStretch(1)
        self.lay.addLayout(btn_row)
        self.lay.addStretch(1)

    def update_data(self, data):
        device = data.get("device") or {}
        self.device.setText(device.get("id") or "--")
        self.site.setText("站点 %s · %s" % (device.get("site") or "--", device.get("time") or ""))
        clear_layout(self.service_lay)
        self.service_lay.addWidget(label("服务状态", name="h1"))
        services = system_service_rows(data)
        for unit in services:
            row = QHBoxLayout()
            row.addWidget(label(unit["name"]), 2)
            row.addWidget(label(unit["state"],
                               color=ACCENT if unit["active"] in ("active", "activating") else WARN))
            self.service_lay.addLayout(row)
        if not services:
            self.service_lay.addWidget(label("暂无服务数据", color=MUTED))
        db = data.get("db") or {}
        self.db_value.setText("数据库：%s" % ("正常" if db.get("ok") else "不可用"))
        self.db_value.setStyleSheet("color: %s;" % (ACCENT if db.get("ok") else WARN))


class _FrameFetcher(QObject):
    """后台取图 + JPEG 解码 + 缩放裁剪；只把完成后的 QImage 交给界面线程。"""

    frame_ready = pyqtSignal(object, int)
    frame_failed = pyqtSignal(str, int)

    def __init__(self, client, width, height, token):
        QObject.__init__(self)
        self.client = client
        self.width = width
        self.height = height
        self.token = token
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="hmi-frame", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        last_raw = None
        while not self._stop.is_set():
            t0 = time.time()
            ok = False
            try:
                raw = self.client.get_bytes("/api/detect/frame")
                if raw == last_raw:
                    ok = True
                else:
                    image = QImage()
                    if not image.loadFromData(raw):
                        raise ValueError("JPEG 解码失败")
                    scaled = image.scaled(self.width, self.height, Qt.KeepAspectRatioByExpanding,
                                          Qt.SmoothTransformation)
                    x = max(0, (scaled.width() - self.width) // 2)
                    y = max(0, (scaled.height() - self.height) // 2)
                    if not self._stop.is_set():
                        self.frame_ready.emit(scaled.copy(x, y, self.width, self.height), self.token)
                    last_raw = raw
                    ok = True
            except Exception as exc:  # noqa: BLE001
                if not self._stop.is_set():
                    self.frame_failed.emit(str(exc)[:80], self.token)
            elapsed = time.time() - t0
            wait = (0.03 if ok else 0.5) - elapsed
            if wait > 0:
                self._stop.wait(wait)


class DetectPage(Page):
    """实时检测页：只读 /api/detect/frame，不直接碰相机设备。"""

    FRAME_W = 720
    FRAME_H = 800

    def __init__(self, hmi):
        Page.__init__(self, hmi, "检测")
        self.lay.addWidget(label("实时检测", name="h1"))
        self.frame_card, lay = card()
        self.frame = QLabel("等待相机画面")
        self.frame.setAlignment(Qt.AlignCenter)
        self.frame.setFixedSize(self.FRAME_W, self.FRAME_H)
        self.frame.setStyleSheet("background: #070a0e; border: 1px solid %s; border-radius: 8px; color: %s;" % (BORDER, MUTED))
        lay.addWidget(self.frame, 0, Qt.AlignHCenter)
        self.result = label("--", name="kpi")
        self.result.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.result)
        self.meta = label("等待画面", color=MUTED)
        self.meta.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.meta)
        self.lay.addWidget(self.frame_card)
        self.lay.addStretch(1)
        self.timer = QTimer(self)
        self.timer.setInterval(125)
        self.timer.timeout.connect(self.refresh)
        self._last_pix = None
        self._frame_failures = 0
        self._tick = 0
        self._detect_enabled = True
        self._camera_enabled = True
        self._running = True
        self._closed_reason = ""
        self._fetcher = None
        self._fetch_token = 0
        self.show_placeholder()

    @staticmethod
    def _flag(value, default=True):
        if isinstance(value, str):
            return value.strip().lower() not in ("", "0", "false", "no", "off")
        return bool(value) if value is not None else bool(default)

    def show_placeholder(self, message="相机画面占位\n连接后显示实时检测"):
        pix = QPixmap(self.FRAME_W, self.FRAME_H)
        pix.fill(QColor("#070a0e"))
        painter = QPainter(pix)
        painter.setPen(QPen(QColor("#1d2632"), 1))
        for x in range(0, self.FRAME_W, 40):
            painter.drawLine(x, 0, x, self.FRAME_H)
        for y in range(0, self.FRAME_H, 40):
            painter.drawLine(0, y, self.FRAME_W, y)
        painter.setPen(QPen(QColor("#8b98a5"), 1))
        font = QFont()
        font.setPointSize(20)
        painter.setFont(font)
        painter.drawText(0, 0, self.FRAME_W, self.FRAME_H, Qt.AlignCenter, message)
        painter.end()
        self.frame.setPixmap(pix)

    def _stop_fetcher(self):
        self._fetch_token += 1
        fetcher = self._fetcher
        self._fetcher = None
        if fetcher is not None:
            try:
                fetcher.stop()
            except Exception:  # noqa: BLE001
                pass

    def _start_fetcher(self):
        self._stop_fetcher()
        token = self._fetch_token
        fetcher = _FrameFetcher(self.hmi.client, self.FRAME_W, self.FRAME_H, token)
        fetcher.frame_ready.connect(self._on_frame)
        fetcher.frame_failed.connect(self._on_frame_failed)
        self._fetcher = fetcher
        fetcher.start()

    def _sync_fetcher(self):
        if (self.hmi.screenshot_mode or not self.timer.isActive()
                or not self._running or not self._camera_enabled):
            if self._fetcher is not None:
                self._stop_fetcher()
            return
        if self._fetcher is None:
            self._start_fetcher()

    def _on_frame(self, image, token):
        if token != self._fetch_token or not self.timer.isActive():
            return
        if not self._running or not self._camera_enabled:
            return
        self._last_pix = QPixmap.fromImage(image)
        self.frame.setPixmap(self._last_pix)
        self._frame_failures = 0
        self._closed_reason = ""

    def _on_frame_failed(self, message, token):
        if token != self._fetch_token or not self.timer.isActive():
            return
        if not self._running or not self._camera_enabled:
            return
        self._frame_failures += 1
        if self._last_pix is None:
            self.show_placeholder()
        if self._last_pix is None or self._frame_failures >= 8:
            self.result.setText("等待相机")
            self.result.setStyleSheet("color: %s;" % WARN)
            self.meta.setText(str(message)[:80])

    def start_preview(self):
        if self.hmi.screenshot_mode:
            self.show_placeholder()
            return
        self._tick = 0
        self._frame_failures = 0
        self._closed_reason = ""
        self.timer.start()
        self.refresh_state()

    def stop_preview(self):
        self.timer.stop()
        self._stop_fetcher()

    def _show_closed(self, message):
        if self._closed_reason == message:
            return
        self._closed_reason = message
        self._last_pix = None
        self._frame_failures = 0
        self.show_placeholder(message)
        self.result.setText(message)
        self.result.setStyleSheet("color: %s;" % WARN)
        self.meta.setText("等待恢复")

    def refresh(self):
        if self.hmi.screenshot_mode:
            return
        if not self._running or not self._camera_enabled:
            self._show_closed("检测服务未运行" if not self._running else "相机已关闭")
            self._sync_fetcher()
            self._tick += 1
            if self._tick % 8 == 0:
                self.refresh_state()
            return
        self._tick += 1
        if self._tick % 8 == 0:
            self.refresh_state()

    def refresh_state(self):
        if self.hmi.screenshot_mode:
            return
        try:
            data = self.hmi.client.get("/api/detect")
            cfg = (data or {}).get("config") or {}
            svc = (data or {}).get("service") or {}
            cam = (data or {}).get("camera") or {}
            self._detect_enabled = self._flag(cfg.get("enabled"), True)
            self._camera_enabled = self._flag(cfg.get("camera_enabled"), True)
            self._running = str(svc.get("active") or "").lower() == "active"
            self._sync_fetcher()
            if not self._running:
                self.result.setText("检测服务未运行")
                self.result.setStyleSheet("color: %s;" % WARN)
                self.meta.setText("请在服务页启动 gateway-detect")
                return
            if not self._camera_enabled:
                self.result.setText("相机已关闭")
                self.result.setStyleSheet("color: %s;" % WARN)
                self.meta.setText("实时画面已停止")
                return
            if not self._detect_enabled:
                self.result.setText("检测已关闭")
                self.result.setStyleSheet("color: %s;" % WARN)
                self.meta.setText("仅显示实时画面 · 帧龄 %s 秒 · %s" % (
                    fmt(cam.get("frame_age"), "", 1), cam.get("device") or "相机"))
                return
            self._closed_reason = ""
            result = str(cam.get("last_result") or "--")
            defects = cam.get("defects")
            self.result.setText("%s · 缺陷 %s" % (result, "--" if defects is None else defects))
            self.result.setStyleSheet("color: %s;" % (DANGER if result == "NG" else ACCENT))
            self.meta.setText("推理 %s ms · 帧龄 %s 秒 · %s" % (
                fmt(cam.get("infer_ms"), "", 1), fmt(cam.get("frame_age"), "", 1),
                cam.get("device") or "相机"))
        except Exception as exc:  # noqa: BLE001
            self.meta.setText("状态读取失败：%s" % str(exc)[:60])

class SetupPage(Page):
    def __init__(self, hmi):
        Page.__init__(self, hmi, "首次引导")
        self.lay.addWidget(label("首次使用", name="h1"))
        steps = [
            "1. 用网线把网关 LAN 口（eth0）接入管理电脑。",
            "2. 浏览器打开 http://192.168.10.48:8080 登录。",
            "3. 在「配置中心 → 从机管理」添加 Modbus 从机。",
            "4. 在「采集轮询」设置轮询间隔与寄存器。",
            "5. 保存并应用后回到本屏查看实时数据。",
            "6. 在「用户」里为工程师创建账号，不要共用管理员。",
        ]
        for text in steps:
            lab = label(text)
            lab.setWordWrap(True)
            self.lay.addWidget(lab)
        retry = QPushButton("重新连接")
        retry.setObjectName("primary")
        retry.setMinimumHeight(72)
        retry.clicked.connect(hmi.refresh_now)
        self.lay.addWidget(retry)
        self.lay.addStretch(1)


class AlarmDialog(QDialog):
    def __init__(self, parent, alert):
        QDialog.__init__(self, parent)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
        self.setFixedWidth(640)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 24, 28, 24)
        sev = severity_of(alert)
        title = {3: "严重告警", 2: "重要告警", 1: "提示"}[sev]
        lay.addWidget(label(title, color=SEVERITY_COLORS[sev], bold=True))
        msg = label(alert.get("message") or alert.get("rule_name") or "-")
        msg.setWordWrap(True)
        lay.addWidget(msg)
        lay.addWidget(label(str(alert.get("ts") or ""), color=MUTED))
        row = QHBoxLayout()
        ack = QPushButton("确认")
        ack.setObjectName("primary")
        ack.clicked.connect(self.accept)
        row.addWidget(ack)
        lay.addLayout(row)


class PinDialog(QDialog):
    """模态数字键盘：输入 PIN 并调服务端校验；错误/锁定提示在弹窗内。"""

    def __init__(self, hmi):
        QDialog.__init__(self, hmi)
        self.hmi = hmi
        self.pin = ""
        self.lock_remaining = 0
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
        self.setModal(True)
        self.setFixedSize(460, 760)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(12)
        lay.addWidget(label("输入 PIN", name="h1"))
        hint = label("进入设置与确认报警需要 PIN", color=MUTED)
        hint.setAlignment(Qt.AlignCenter)
        lay.addWidget(hint)
        self.display = label("—", name="kpi")
        self.display.setAlignment(Qt.AlignCenter)
        self.display.setFixedHeight(72)
        lay.addWidget(self.display)
        self.message = label("", color=DANGER)
        self.message.setAlignment(Qt.AlignCenter)
        self.message.setFixedHeight(44)
        lay.addWidget(self.message)
        grid = QGridLayout()
        grid.setSpacing(10)
        keys = ("1", "2", "3", "4", "5", "6", "7", "8", "9", "清除", "0", "退格")
        for i, key in enumerate(keys):
            btn = QPushButton(key)
            btn.setMinimumHeight(88)
            btn.clicked.connect(lambda _=False, k=key: self._press(k))
            grid.addWidget(btn, i // 3, i % 3)
        lay.addLayout(grid, 1)
        row = QHBoxLayout()
        row.setSpacing(10)
        cancel = QPushButton("取消")
        cancel.setMinimumHeight(76)
        cancel.clicked.connect(self.reject)
        ok = QPushButton("确定")
        ok.setObjectName("primary")
        ok.setMinimumHeight(76)
        ok.clicked.connect(self._submit)
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)
        self.countdown = QTimer(self)
        self.countdown.timeout.connect(self._tick_lock)

    def _update_display(self):
        self.display.setText("●" * len(self.pin) if self.pin else "—")

    def _press(self, key):
        if self.lock_remaining > 0:
            return
        if key == "清除":
            self.pin = ""
        elif key == "退格":
            self.pin = self.pin[:-1]
        elif len(self.pin) < 6:
            self.pin += key
        if self.lock_remaining <= 0:
            self.message.setText("")
        self._update_display()

    def _submit(self):
        if self.lock_remaining > 0:
            return
        if len(self.pin) < 4:
            self.message.setText("PIN 为 4~6 位数字")
            return
        try:
            self.hmi.client.pin_verify(self.pin)
        except Exception as exc:
            code = getattr(exc, "code", "ERR")
            extra = getattr(exc, "extra", {}) or {}
            if code == "PIN_LOCKED":
                self._start_lock(int(extra.get("retry_after") or 300))
            elif code == "UNREACHABLE":
                self.message.setText("网关服务不可达，无法校验")
            else:
                self.message.setText(str(exc))
            self.pin = ""
            self._update_display()
            return
        self.accept()

    def _start_lock(self, seconds):
        self.lock_remaining = max(1, seconds)
        self._tick_lock()
        self.countdown.start(1000)

    def _tick_lock(self):
        if self.lock_remaining <= 0:
            self.countdown.stop()
            self.message.setText("")
            return
        self.message.setText("已锁定，请 %d 秒后再试" % self.lock_remaining)
        self.lock_remaining -= 1


class LockPage(QWidget):
    """全屏锁页（PIN 启用且 view_required 时）：时钟 + 设备名 + 点按解锁。"""

    def __init__(self, hmi):
        QWidget.__init__(self)
        self.hmi = hmi
        self.title = "锁定"
        lay = QVBoxLayout(self)
        lay.setContentsMargins(40, 60, 40, 40)
        lay.setSpacing(16)
        lay.addStretch(2)
        self.clock_label = label("--:--", size=64, bold=True)
        self.clock_label.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.clock_label)
        self.date_label = label(time.strftime("%Y-%m-%d %A"), color=MUTED)
        self.date_label.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.date_label)
        self.device_label = label("RK3588 智能网关", color=MUTED)
        self.device_label.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.device_label)
        lay.addStretch(1)
        self.status_label = label("", color=DANGER)
        self.status_label.setAlignment(Qt.AlignCenter)
        self.status_label.setWordWrap(True)
        lay.addWidget(self.status_label)
        unlock = QPushButton("点按解锁")
        unlock.setObjectName("primary")
        unlock.setMinimumHeight(96)
        unlock.clicked.connect(self._unlock)
        lay.addWidget(unlock)
        tip = label("未设置 PIN 时可在 Web「系统」页关闭锁屏", color=MUTED)
        tip.setAlignment(Qt.AlignCenter)
        tip.setWordWrap(True)
        lay.addWidget(tip)
        self.tip = tip
        lay.addStretch(2)

    def set_pin_enabled(self, enabled):
        if enabled:
            self.tip.setText("输入 4–6 位 PIN 解锁\n忘记 PIN：串口删除 /etc/gateway/hmi-pin.json 后重设")
        else:
            self.tip.setText("未设置 PIN 时可在 Web「系统」页关闭锁屏")

    def set_status(self, text, color=DANGER):
        self.status_label.setText(text)
        self.status_label.setStyleSheet("color: %s;" % color)

    def _unlock(self):
        self.hmi.ask_pin()


class HMI(QWidget):
    def __init__(self, client=None, screenshot_mode=False):
        QWidget.__init__(self)
        self.client = client or ApiClient()
        self.screenshot_mode = screenshot_mode
        self.payload = {}
        self.pin = {}
        self.unlocked = False
        self._last_active = time.time()
        self.seen_alerts = set()
        self._boot_pin_known = bool(screenshot_mode)
        self.setWindowFlags(Qt.FramelessWindowHint)
        self.setFixedSize(W, H)
        self.setStyleSheet(APP_STYLE)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QFrame()
        header.setFixedHeight(112)
        header.setStyleSheet("QFrame { background: %s; border-bottom: 1px solid %s; }" % (PANEL, BORDER))
        hlay = QHBoxLayout(header)
        hlay.setContentsMargins(22, 12, 22, 12)
        title_col = QVBoxLayout()
        title_col.addWidget(label("RK3588 智能网关", name="title"))
        self.site_label = label("板端监控", color=MUTED)
        title_col.addWidget(self.site_label)
        hlay.addLayout(title_col, 1)
        right = QVBoxLayout()
        self.time_label = label("--:--:--", color=MUTED)
        self.time_label.setAlignment(Qt.AlignRight)
        right.addWidget(self.time_label)
        self.status_label = label("连接中", color=WARN)
        self.status_label.setAlignment(Qt.AlignRight)
        right.addWidget(self.status_label)
        hlay.addLayout(right)
        self.lock_button = QPushButton("锁定")
        self.lock_button.setMinimumWidth(96)
        self.lock_button.clicked.connect(self.lock_now)
        self.lock_button.hide()
        hlay.addWidget(self.lock_button)
        root.addWidget(header)

        self.banner = label("网关服务不可达，正在重试…", color="#2b1d00")
        self.banner.setStyleSheet("background: %s; color: #2b1d00; padding: 10px; font-weight: 600;" % WARN)
        self.banner.setAlignment(Qt.AlignCenter)
        self.banner.setFixedHeight(52)
        self.banner.hide()
        root.addWidget(self.banner)

        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.overview = OverviewPage(self)
        self.slaves = SlavesPage(self)
        self.detail = SlaveDetailPage(self)
        self.alerts = AlertsPage(self)
        self.settings = SettingsPage(self)
        self.system = SystemPage(self)
        self.detect = DetectPage(self)
        self.setup = SetupPage(self)
        self.lockpage = LockPage(self)
        for page in (self.overview, self.slaves, self.detail, self.alerts,
                     self.settings, self.system, self.detect, self.setup, self.lockpage):
            self.stack.addWidget(page)

        self.nav = QFrame()
        self.nav.setFixedHeight(96)
        self.nav.setStyleSheet("QFrame { background: %s; border-top: 1px solid %s; }" % (PANEL, BORDER))
        nlay = QHBoxLayout(self.nav)
        nlay.setContentsMargins(0, 0, 0, 0)
        nlay.setSpacing(0)
        self.nav_buttons = []
        for text, page in (("总览", self.overview), ("从机", self.slaves),
                           ("检测", self.detect), ("报警", self.alerts),
                           ("设置", self.settings), ("系统", self.system)):
            btn = QPushButton(text)
            btn.setObjectName("nav")
            btn.setCheckable(True)
            btn.clicked.connect(lambda _=False, p=page: self.show_page(p))
            nlay.addWidget(btn, 1)
            self.nav_buttons.append(btn)
        root.addWidget(self.nav)
        self.nav_buttons[0].setChecked(True)
        if not screenshot_mode:
            self.stack.setCurrentWidget(self.lockpage)
            self.nav.setEnabled(False)
            self.lock_button.hide()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_now)
        if not screenshot_mode:
            self.timer.start(5000)
        self.clock = QTimer(self)
        self.clock.timeout.connect(self._tick)
        self.clock.start(1000)
        self.autolock_timer = QTimer(self)
        self.autolock_timer.timeout.connect(self._check_autolock)
        self.autolock_timer.start(60000)

        # 空闲熄屏：黑遮罩 + 背光 0；触摸/按键一次即亮（首击被吞掉，避免误触）。
        self.blank_overlay = QLabel(self)
        self.blank_overlay.setStyleSheet("background: #000;")
        self.blank_overlay.setGeometry(0, 0, W, H)
        self.blank_overlay.hide()
        self._blanked = False
        self._screen_saved = {}
        self._wake_guard = 0.0
        self.screen_timer = QTimer(self)
        self.screen_timer.timeout.connect(self._check_screen)
        if not screenshot_mode:
            # 上次被 kill 时可能留下亮度 0，启动自愈。
            SP.ensure_visible()
            if SCREEN_OFF_SECONDS > 0:
                self.screen_timer.start(5000)

    def eventFilter(self, obj, event):
        etype = event.type()
        if etype in (QEvent.MouseButtonPress, QEvent.KeyPress):
            if self._blanked:
                self._screen_on()
                return True
            if time.time() < self._wake_guard:
                # 触摸会再合成鼠标事件：唤醒后的 0.4s 内一并吞掉。
                self._wake_guard = 0.0
                return True
            self._last_active = time.time()
        return False

    def _tick(self):
        self.time_label.setText(time.strftime("%H:%M:%S"))
        self.lockpage.clock_label.setText(time.strftime("%H:%M"))
        self.lockpage.date_label.setText(time.strftime("%Y-%m-%d %A"))

    def _pin_enabled(self):
        return bool((self.pin or {}).get("enabled"))

    def show_banner(self, text, kind="warn"):
        """顶部横幅提示：warn=黄底（离线/失败），ok=绿底（操作成功）。"""
        if kind == "ok":
            bg, fg = "#12351f", "#d7ffdf"
        else:
            bg, fg = WARN, "#2b1d00"
        self.banner.setStyleSheet(
            "background: %s; color: %s; padding: 10px; font-weight: 600;" % (bg, fg))
        self.banner.setText(text)
        self.banner.show()

    def _sync_nav(self, page):
        for btn in self.nav_buttons:
            btn.setChecked(bool(page is not None and btn.text() in (page.title,)))

    def _apply_lock_state(self, unreachable=False):
        """按 pin 状态应用锁屏：未启用=原行为；view_required 且未解锁=锁页。"""
        pin = self.pin or {}
        if not self._boot_pin_known:
            if not pin:
                self.lockpage.set_status("网关服务不可达，正在重试…" if unreachable else "正在连接网关服务…")
                self.stack.setCurrentWidget(self.lockpage)
                self.nav.setEnabled(False)
                self.lock_button.hide()
                self._sync_nav(None)
                return
            self._boot_pin_known = True
        enabled = bool(pin.get("enabled"))
        self.lockpage.set_pin_enabled(enabled)
        if not enabled:
            self.unlocked = True
        self.lock_button.setVisible(enabled and self.unlocked)
        if enabled and pin.get("view_required") and not self.unlocked:
            if unreachable:
                self.lockpage.set_status("网关服务不可达，解锁暂不可用，重试中…")
            elif pin.get("locked") and pin.get("locked_until"):
                local = _local_hms(pin.get("locked_until"))
                self.lockpage.set_status(("已锁定至 %s" % local) if local else "已锁定，请稍后重试")
            else:
                self.lockpage.set_status("")
            self.stack.setCurrentWidget(self.lockpage)
            self.nav.setEnabled(False)
            self._sync_nav(None)
            return
        self.nav.setEnabled(True)
        current = self.stack.currentWidget()
        if current is self.lockpage:
            self.show_page(self.overview)
        elif enabled and not self.unlocked and current is self.settings:
            self.show_page(self.overview)

    def ask_pin(self):
        """弹数字键盘校验 PIN；成功置 unlocked 并应用锁态。"""
        dlg = PinDialog(self)
        if dlg.exec_() == QDialog.Accepted:
            self.unlocked = True
            self._last_active = time.time()
            self._apply_lock_state()
            return True
        return False

    def lock_now(self):
        self.unlocked = False
        self._apply_lock_state()

    def _check_autolock(self):
        pin = self.pin or {}
        if not pin.get("enabled") or not self.unlocked:
            return
        try:
            minutes = int(pin.get("autolock_minutes") or 0)
        except (TypeError, ValueError):
            minutes = 0
        if minutes <= 0:
            return
        if time.time() - self._last_active >= minutes * 60:
            self.unlocked = False
            self._apply_lock_state()

    def _check_screen(self):
        if self.screenshot_mode or SCREEN_OFF_SECONDS <= 0 or self._blanked:
            return
        if QApplication.activeModalWidget() is not None:
            return  # PIN/报警弹窗期间不熄屏
        if time.time() - self._last_active < SCREEN_OFF_SECONDS:
            return
        self._screen_off()

    def _screen_off(self):
        self._screen_saved = SP.blank()
        self.blank_overlay.setGeometry(0, 0, self.width(), self.height())
        self.blank_overlay.show()
        self.blank_overlay.raise_()
        self._blanked = True

    def _screen_on(self):
        if not self._blanked:
            return
        SP.restore(self._screen_saved)
        self._screen_saved = {}
        self.blank_overlay.hide()
        self._blanked = False
        self._last_active = time.time()
        self._wake_guard = self._last_active + 0.4

    def show_page(self, page):
        if page is self.settings and self._pin_enabled() and not self.unlocked:
            if not self.ask_pin():
                self._sync_nav(self.stack.currentWidget())
                return
        self.stack.setCurrentWidget(page)
        self._sync_nav(page)
        if page is not self.detect:
            self.detect.stop_preview()
        if page is self.detect:
            self.detect.start_preview()
        if page is self.slaves:
            self.slaves.update_data(self.payload)
        if page is self.alerts:
            self.alerts.update_data(self.payload)
        if page is self.settings:
            self.settings.update_data(self.payload)

    def go_slaves(self):
        self.show_page(self.slaves)

    def open_slave(self, sid, item):
        history = None
        if not self.screenshot_mode:
            try:
                data = self.client.slave(sid)
                item = (data or {}).get("slave") or item
                history = (data or {}).get("history") or []
            except Exception:
                pass
        self.detail.show_slave(item, history)
        self.detect.stop_preview()
        self.stack.setCurrentWidget(self.detail)
        for btn in self.nav_buttons:
            btn.setChecked(False)

    def ack_alert(self, alert_id):
        if self._pin_enabled() and not self.unlocked:
            if not self.ask_pin():
                return
        try:
            result = self.client.ack_alerts([alert_id]) or {}
        except Exception as exc:
            self.show_banner("确认报警失败：%s" % exc, "warn")
            return
        self.refresh_now()
        self.show_banner("已确认 %d 条报警" % int(result.get("acked", 0)), "ok")

    def refresh_now(self):
        try:
            data = self.client.bootstrap()
        except Exception as exc:
            self.show_banner(
                "网关服务不可达（%s），正在重试…" % getattr(exc, "code", "ERR"), "warn")
            self.status_label.setText("离线")
            self.status_label.setStyleSheet("color: %s;" % DANGER)
            self._apply_lock_state(unreachable=True)
            if not self.payload and self.screenshot_mode:
                self.stack.setCurrentWidget(self.setup)
            return
        self.banner.hide()
        self.status_label.setText("在线")
        self.status_label.setStyleSheet("color: %s;" % ACCENT)
        self.payload = data
        self.pin = data.get("pin") or {}
        self.site_label.setText((data.get("device") or {}).get("site") or "板端监控")
        current = self.stack.currentWidget()
        for page in (self.overview, self.slaves, self.alerts, self.settings, self.system):
            if page is self.alerts and self.alerts.has_selection():
                # 用户正在勾选：本轮跳过重建，避免 5s 刷新冲掉选中
                continue
            try:
                page.update_data(data)
            except Exception:
                pass
        if current is self.detail and self.detail.slave:
            pass
        self._apply_lock_state()
        self._maybe_alert(data)

    def _maybe_alert(self, data):
        if self.screenshot_mode:
            return
        alerts = data.get("alerts") or []
        fresh = [a for a in alerts if a.get("id") not in self.seen_alerts]
        for item in reversed(fresh):
            self.seen_alerts.add(item.get("id"))
            level = str(item.get("level") or "").upper()
            if (severity_of(item) >= 3 or level in ("L2", "2")) and alert_is_fresh(item):
                AlarmDialog(self, item).exec_()


def fixture_payload():
    return {
        "device": {"id": "rk3588-gw-aaa111bbb222cccc", "site": "factory-A",
                   "time": "2026-12-10T19:40:00"},
        "host": {
            "hostname": "ATK-DLRK3588", "kernel": "6.12.69",
            "uptime_seconds": 75600, "cpu_count": 8,
            "cpu": {"count": 8, "percent": 12.0, "loadavg": [0.2, 0.0, 0.0]},
            "loadavg": [0.2, 0.0, 0.0],
            "memory": {"total_bytes": 8589934592, "available_bytes": 5841155522,
                       "used_bytes": 2748779069, "used_percent": 32.0},
            "disk": {"total_bytes": 34359738368, "used_bytes": 1717986918,
                     "free_bytes": 32641751450, "used_percent": 5.0},
        },
        "slaves": [
            {"id": "slave-1", "name": "1号压机", "mode": "tcp", "host": "127.0.0.1",
             "port": 5020, "unit_id": 1, "online": True, "connection": "online",
             "temperature": 42.5, "pressure": 101.3, "level": "ok", "alarms": [],
             "last_ts": "2026-12-10T19:39:58"},
            {"id": "slave-2", "name": "2号压机", "mode": "tcp", "host": "127.0.0.1",
             "port": 5021, "unit_id": 2, "online": False, "connection": "unreachable",
             "temperature": None, "pressure": None, "level": "unknown",
             "alarms": ["未接入"], "last_ts": "2026-12-10T17:37:31"},
        ],
        "alerts": [
            {"id": 7, "rule_name": "高温报警", "level": "L1", "severity": 2,
             "message": "温度 63.0°C 超过阈值 60°C", "ts": "2026-12-10T19:36:12"},
            {"id": 8, "rule_name": "高温停机", "level": "L2", "severity": 3,
             "message": "温度 82.4°C 超过停机阈值 80°C", "ts": "2026-12-10T19:39:02"},
        ],
        "services": [
            {"unit": "gateway-control", "name": "网关主控", "active": "active"},
            {"unit": "gateway-uplink", "name": "上行链路", "active": "active"},
            {"unit": "gateway-detect", "name": "从机检测", "active": "active"},
            {"unit": "gateway-mqtt-ingest", "name": "从机接入", "active": "active"},
        ],
        "db": {"ok": True, "detail": None},
        "pin": {"enabled": True, "view_required": True, "autolock_minutes": 0,
                "locked": False, "locked_until": None,
                "updated_at": "2026-12-10T19:00:00"},
        "config": {
            "gateway": {"device_id": "rk3588-gw-aaa111bbb222cccc", "site": "factory-A"},
            "modbus": {"poll_interval": 1.0},
            "rules": [
                {"name": "高温报警", "type": "threshold", "register": "temperature", "op": ">", "value": 60, "level": "L1", "severity": "medium"},
                {"name": "连续NG", "type": "ng_consecutive", "window": 3, "level": "L2", "severity": "high"},
            ],
            "detect": {"enabled": True, "conf_thres": 0.5},
        },
    }


def render_screenshots(hmi, outdir):
    os.makedirs(outdir, exist_ok=True)
    fixture = fixture_payload()
    hmi.payload = fixture
    hmi.pin = fixture["pin"]
    hmi.unlocked = True
    hmi.site_label.setText("factory-A")
    hmi.status_label.setText("在线")
    hmi.status_label.setStyleSheet("color: %s;" % ACCENT)
    hmi.time_label.setText("19:40:00")
    hmi.lockpage.clock_label.setText("19:40")
    hmi.lockpage.date_label.setText("2026-12-10 星期四")
    for page in (hmi.overview, hmi.slaves, hmi.alerts, hmi.settings, hmi.system):
        page.update_data(fixture)
    hmi.settings.loaded = True
    hmi.settings.load(fixture)
    pages = [("overview", hmi.overview), ("slaves", hmi.slaves),
             ("alerts", hmi.alerts), ("settings", hmi.settings),
             ("system", hmi.system), ("detect", hmi.detect),
             ("setup", hmi.setup)]
    hmi.detail.show_slave(fixture["slaves"][0], [
        {"ts": "2026-12-10T19:39:5%d" % i, "temperature": 42 + i * 0.3, "pressure": 101.2}
        for i in range(8)])
    pages.insert(2, ("slave-detail", hmi.detail))
    paths = []

    def grab(name, widget):
        path = os.path.join(outdir, "hmi-%s.png" % name)
        pix = widget.grab()
        if not pix.save(path, "PNG"):
            raise SystemExit("截图保存失败: %s" % path)
        size = os.path.getsize(path)
        if size < 20000:
            raise SystemExit("截图过小: %s %d" % (path, size))
        paths.append((name, path, size))

    for name, page in pages:
        hmi.stack.setCurrentWidget(page)
        QApplication.processEvents()
        grab(name, hmi)
    # 锁屏页（view_required 且未解锁）
    hmi.unlocked = False
    hmi._apply_lock_state()
    QApplication.processEvents()
    grab("lock", hmi)
    hmi.unlocked = True
    hmi._apply_lock_state()
    # PIN 数字键盘弹窗
    dlg = PinDialog(hmi)
    dlg.pin = "246"
    dlg._update_display()
    QApplication.processEvents()
    grab("pin-dialog", dlg)
    for name, path, size in paths:
        print("SHOT %s %s %d" % (name, path, size))
    print("OK hmi_screenshots=%d" % len(paths))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--screenshot", default="")
    parser.add_argument("--fullscreen", action="store_true")
    args = parser.parse_args()

    app = QApplication(sys.argv)
    families = QFontDatabase().families()
    for name in ("WenQuanYi Zen Hei", "Noto Sans CJK SC", "Source Han Sans SC",
                 "Microsoft YaHei", "SimHei", "DejaVu Sans"):
        if name in families:
            app.setFont(QFont(name, 16))
            break
    else:
        app.setFont(QFont("Sans Serif", 16))

    hmi = HMI(ApiClient(args.base), screenshot_mode=bool(args.screenshot))
    if args.screenshot:
        render_screenshots(hmi, args.screenshot)
        return 0
    app.aboutToQuit.connect(hmi._screen_on)
    app.installEventFilter(hmi)
    if args.fullscreen:
        hmi.showFullScreen()
    else:
        hmi.show()
    hmi.refresh_now()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
