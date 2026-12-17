#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""webui 离线自测：路由/schema/静态/HTTP 包络/回环板端/配置保存。

不依赖 MySQL、systemd、板端；全部在临时目录里跑。
用法: python tools/test_webui.py
"""
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "project", "gateway")
sys.path.insert(0, GW)

import yaml  # noqa: E402

from api_registry import API_ROUTES  # noqa: E402
from webui import app as webapp  # noqa: E402
from webui import config_schema, handlers  # noqa: E402
from webui import services as web_services  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s %s" % (name, detail))


def make_config(tmp):
    src = os.path.join(GW, "config.yaml")
    with open(src, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg.setdefault("database", {})["enabled"] = False
    cfg.setdefault("storage", {})["db_path"] = os.path.join(tmp, "queue.db")
    cfg.setdefault("detect", {})["output_dir"] = os.path.join(tmp, "out")
    os.makedirs(os.path.join(tmp, "out"), exist_ok=True)
    path = os.path.join(tmp, "config.yaml")
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
    return path


class Ctx(object):
    def __init__(self, path, body):
        self.config_path = path
        self.body = body
        self.db = None
        self.user_id = 1
        self.username = "tester"
        self.ip = "127.0.0.1"
        self.request_id = "test"
        self.cfg = {}

    def database(self):
        return None

    def log(self, message):
        pass


def http(url, method="GET", body=None, headers=None, timeout=8):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


def main():
    # 本机 Windows 沙箱下 tempfile.mkdtemp() 生成的 0700 目录子目录会被 ACL 拒绝，
    # 这里改用默认权限的唯一临时目录，测试内容不变。
    tmp = os.path.join(tempfile.gettempdir(), "gw-webui-" + os.urandom(4).hex())
    os.makedirs(tmp)
    cfg_path = make_config(tmp)
    os.environ["GATEWAY_BACKUP_DIR"] = os.path.join(tmp, "backups")
    os.environ["GATEWAY_CONFIG"] = cfg_path
    os.environ["GATEWAY_HMI_PIN"] = os.path.join(tmp, "hmi-pin.json")

    # 1) 路由一致性
    registry = set((r["method"], r["path"]) for r in API_ROUTES)
    web = set((r["method"], r["path"]) for r in handlers.ROUTES)
    check("routes.registry=76", len(registry) == 76, len(registry))
    check("routes.web=77", len(web) == 77, len(web))
    check("routes.covered", registry <= web,
          "missing=%s" % sorted(registry - web))
    check("routes.bootstrap_post", ("POST", "/api/board/bootstrap") in web)
    check("routes.pin_verify", ("POST", "/api/board/pin/verify") in web)
    check("routes.hmi_pin", ("PUT", "/api/system/hmi-pin") in web)
    check("routes.alerts_delete", ("POST", "/api/alerts/delete") in web)
    check("routes.board_alerts_ack", ("POST", "/api/board/alerts/ack") in web)
    check("routes.board_alerts_delete", ("POST", "/api/board/alerts/delete") in web)
    check("routes.metrics", ("GET", "/api/metrics") in web)
    check("routes.backups", ("GET", "/api/system/backups") in web and
          ("POST", "/api/system/backup") in web)
    app_source = open(os.path.join(GW, "webui", "app.py"), encoding="utf-8").read()
    check("web.api.frame_no_record",
          'path in ("/api/health", "/api/version", "/api/detect/frame")' in app_source and
          'if path == "/api/detect/frame":' in app_source)

    # 2) schema
    pages = config_schema.pages()
    ids = [p["id"] for p in pages]
    check("schema.pages=17", len(pages) == 17, ids)
    for pid in ("gateway", "storage", "slaves", "polling", "rules", "mqtt",
                "detect", "vpn", "security", "image", "users", "ota", "fleet", "system", "backup", "database", "protocols"):
        check("schema.page.%s" % pid, pid in ids)
    fields = set(f["path"] for p in pages for f in p.get("fields", []))
    check("schema.network.fields",
          "security.network.enabled" in fields and "security.network.management_if" in fields and
          "security.network.business_cidrs" in fields and "security.network.rollback_seconds" in fields,
          sorted(x for x in fields if x.startswith("security.network")))
    check("schema.mtls.fields",
          "mqtt.mtls_enabled" in fields and "mqtt.mtls_gateway_cn" in fields and "mqtt.mqtts_port" in fields,
          sorted(x for x in fields if x.startswith("mqtt.m")))
    check("schema.health.fields",
          all(x in fields for x in ("health.queue_age_warn_seconds",
                                    "health.disk_free_percent",
                                    "health.cert_warn_days",
                                    "health.backup_warn_hours")),
          sorted(x for x in fields if x.startswith("health.")))
    check("schema.mtls.client_fields",
          all(x in fields for x in ("mqtt.client_ca", "mqtt.client_cert", "mqtt.client_key")))
    check("schema.camera.fields",
          all(x in fields for x in ("detect.camera_device", "detect.camera_width",
                                    "detect.camera_height", "detect.camera_fps",
                                    "detect.camera_event_interval", "detect.camera_rotate",
                                    "detect.camera_mirror", "detect.camera_color_fix")),
          sorted(x for x in fields if x.startswith("detect.camera")))
    clean_cam, errors_cam = config_schema.validate_values("detect", {
        "detect.camera_enabled": False,
        "detect.camera_device": "/dev/video-camera0", "detect.camera_width": 1280,
        "detect.camera_height": 720, "detect.camera_fps": 8,
        "detect.camera_event_interval": 2, "detect.camera_rotate": 270,
        "detect.camera_mirror": True, "detect.camera_color_fix": True})
    _, bad_cam = config_schema.validate_values("detect", {"detect.camera_device": "video0",
                                                          "detect.camera_rotate": 45})
    check("schema.camera.valid", not errors_cam and clean_cam.get("detect.camera_width") == 1280
          and clean_cam.get("detect.camera_rotate") == 270
          and clean_cam.get("detect.camera_enabled") is False and bool(bad_cam), (errors_cam, bad_cam))
    mirror_field = next(f for p in pages if p.get("id") == "detect"
                        for f in p.get("fields", []) if f.get("path") == "detect.camera_mirror")
    check("schema.camera.mirror",
          mirror_field.get("label") == "画面左右镜像" and mirror_field.get("default") is False
          and clean_cam.get("detect.camera_mirror") is True,
          (mirror_field.get("label"), mirror_field.get("default"), clean_cam.get("detect.camera_mirror")))
    camera_field = next(f for p in pages if p.get("id") == "detect"
                        for f in p.get("fields", []) if f.get("path") == "detect.camera_enabled")
    check("schema.camera.enabled",
          camera_field.get("label") == "启用相机采集" and camera_field.get("type") == "bool"
          and camera_field.get("default") is True and "仅相机模式" in camera_field.get("help", ""),
          (camera_field.get("label"), camera_field.get("default")))
    check("schema.protocols.fields",
          "protocols.modbus_slave.enabled" in fields and "protocols.opcua.port" in fields and
          "protocols.mqtt_cmd.enabled" in fields,
          sorted(x for x in fields if x.startswith("protocols.")))
    clean_proto, errors_proto = config_schema.validate_values(
        "protocols", {"protocols.opcua.port": 4841, "protocols.modbus_slave.port": 15021,
                      "protocols.modbus_slave.unit_id": 3})
    check("schema.protocols.valid",
          not errors_proto and clean_proto.get("protocols.opcua.port") == 4841
          and clean_proto.get("protocols.modbus_slave.unit_id") == 3, errors_proto)
    bad_proto, errors_bad_proto = config_schema.validate_values(
        "protocols", {"protocols.modbus_slave.unit_id": 999})
    check("schema.protocols.invalid", bool(errors_bad_proto) and not bad_proto, errors_bad_proto)
    check("schema.ota.fields",
          "ota.channel" in fields and "ota.allow_downgrade" in fields,
          sorted(x for x in fields if x.startswith("ota.")))
    clean_ota, errors_ota = config_schema.validate_values(
        "ota", {"ota.channel": "beta", "ota.allow_downgrade": True})
    check("schema.ota.valid",
          clean_ota.get("ota.channel") == "beta" and clean_ota.get("ota.allow_downgrade") is True
          and not errors_ota, errors_ota)
    clean_net, errors_net = config_schema.validate_values("security", {
        "security.network.enabled": True, "security.network.management_if": "eth0",
        "security.network.wan_if": "wlx0", "security.network.business_cidrs": "192.168.30.0/24",
        "security.network.rollback_seconds": 120})
    check("schema.network.valid", not errors_net and clean_net.get("security.network.management_if") == "eth0",
          errors_net)
    bad_net, errors_bad_net = config_schema.validate_values("security", {"security.network.management_if": "bad if"})
    check("schema.network.iface.invalid", bool(errors_bad_net) and not bad_net, errors_bad_net)
    clean, errors = config_schema.validate_values("polling", {"modbus.poll_interval": 2.5})
    check("schema.valid", clean.get("modbus.poll_interval") == 2.5 and not errors, errors)
    clean, errors = config_schema.validate_values("polling", {"modbus.poll_interval": 0})
    check("schema.invalid", bool(errors), errors)
    clean, errors = handlers._validate_rules([
        {"name": "高温", "type": "threshold", "register": "temperature", "op": ">", "value": 60, "level": "L1"},
        {"name": "NG", "type": "ng_consecutive", "window": 3, "level": "L2"},
    ])
    check("schema.rules", len(clean) == 2 and not errors, errors)
    clean_sev, errors_sev = handlers._validate_rules([
        {"name": "高温", "type": "threshold", "value": 60, "level": "L1", "severity": "high"}])
    check("schema.rules.severity",
          len(clean_sev) == 1 and clean_sev[0]["severity"] == "high" and not errors_sev,
          errors_sev)
    bad_sev, errors_bad = handlers._validate_rules([
        {"name": "高温", "type": "threshold", "value": 60, "level": "L1", "severity": "urgent"}])
    check("schema.rules.severity.invalid", bool(errors_bad) and not bad_sev, errors_bad)
    clean, errors = handlers._validate_slaves([
        {"id": "slave-1", "mode": "tcp", "host": "127.0.0.1", "port": 5020, "unit_id": 1}])
    check("schema.slaves", clean and clean[0]["port"] == 5020 and not errors, errors)
    mqtt_rows, mqtt_err = handlers._validate_slaves([
        {"id": "slave-mqtt", "name": "MQTT 机", "mode": "mqtt",
         "host": "ignored", "port": 502, "unit_id": 255}])
    check("schema.slaves.mqtt",
          not mqtt_err and len(mqtt_rows) == 1 and mqtt_rows[0]["mode"] == "mqtt" and
          "unit_id" not in mqtt_rows[0], (mqtt_rows, mqtt_err))
    bad_mode, mode_err = handlers._validate_slaves([{"id": "s1", "mode": "modbus"}])
    check("schema.slaves.mqtt.bad_mode", bool(mode_err) and not bad_mode, mode_err)
    mqtt_page = [p for p in pages if p["id"] == "mqtt"][0]
    mqtt_paths = [f["path"] for f in mqtt_page["fields"]]
    ingest_help = [f for f in mqtt_page["fields"] if f["path"] == "mqtt.ingest_enabled"][0].get("help", "")
    check("schema.mqtt.ingest",
          "mqtt.ingest_enabled" in mqtt_paths and "mqtt.offline_timeout" in mqtt_paths and
          "gateway-mqtt-ingest" in mqtt_page["restart_units"] and
          all(k in ingest_help for k in ("作用：", "主题前缀", "从机 ID", "从机管理",
                                        "示例：gateway/rk3588/slave/slave-1/telemetry")),
          (mqtt_paths, ingest_help))
    clean, errors = config_schema.validate_values("mqtt", {"mqtt.qos": "1"})
    check("schema.mqtt.qos.string", clean.get("mqtt.qos") == 1 and not errors, (clean, errors))
    clean, errors = config_schema.validate_values("mqtt", {"mqtt.qos": "3"})
    check("schema.mqtt.qos.invalid", not clean and bool(errors), (clean, errors))
    clean, errors = config_schema.validate_values("polling", {"modbus.baudrate": "9600"})
    check("schema.baudrate.string", clean.get("modbus.baudrate") == 9600 and not errors, (clean, errors))
    poll_page = [p for p in pages if p["id"] == "polling"][0]
    poll_fields = {f["path"]: f for f in poll_page["fields"]}
    check("schema.control.fields",
          all(k in poll_fields for k in (
              "control.safe_level", "control.safe_on_start", "control.safe_write_on_offline",
              "control.safe_write_on_exit", "control.verify_readback", "control.write_on_change",
              "control.heartbeat_register", "control.heartbeat_period")) and
          poll_fields["control.safe_level"].get("group") == "advanced" and
          poll_fields["control.heartbeat_period"].get("unit") == "秒", poll_fields.keys())
    vpn_page = [p for p in pages if p["id"] == "vpn"][0]
    vpn_fields = {f["path"]: f for f in vpn_page["fields"]}
    check("schema.vpn.fields",
          all(k in vpn_fields for k in (
              "vpn.remote_gw", "vpn.local_id", "vpn.remote_id", "vpn.remote_net",
              "vpn.vendor", "vpn.ike_proposal", "vpn.esp_proposal",
              "vpn.aka_k", "vpn.aka_opc", "vpn.eap_id")) and
          vpn_fields["vpn.aka_k"]["type"] == "secret" and
          vpn_fields["vpn.aka_opc"]["type"] == "secret" and
          vpn_fields["vpn.local_net"].get("group") == "advanced" and
          vpn_page.get("restart_units") == [], vpn_fields.keys())
    sec_page = [p for p in pages if p["id"] == "security"][0]
    sec_fields = {f["path"]: f for f in sec_page["fields"]}
    check("schema.security.fields",
          all(k in sec_fields for k in (
              "security.web.enabled", "security.web.host", "security.web.port",
              "security.web.cert", "security.web.key", "security.web.allowed_cidrs",
              "security.network.business_cidrs", "security.network.forward_whitelist_enabled",
              "security.network.forward_whitelist",
              "security.alert.webhook_url", "security.alert.min_severity",
              "security.alert.timeout")) and
          sec_fields["security.web.cert"].get("group") == "advanced" and
          sec_fields["security.web.allowed_cidrs"].get("label") == "管理白名单（IP/CIDR）" and
          sec_fields["security.network.business_cidrs"].get("label") == "业务白名单（IP/CIDR）" and
          sec_fields["security.network.forward_whitelist_enabled"].get("default") is False and
          sec_fields["security.network.forward_whitelist"].get("label") == "转发白名单（源 IP/CIDR）",
          sec_fields.keys())
    clean, errors = config_schema.validate_values("vpn", {
        "vpn.aka_k": "00112233445566778899AABBCCDDEEFF",
        "vpn.aka_opc": "ffeeddccbbaa99887766554433221100"})
    check("schema.vpn.secret", clean.get("vpn.aka_k") == "00112233445566778899aabbccddeeff" and
          clean.get("vpn.aka_opc") == "ffeeddccbbaa99887766554433221100" and not errors,
          (clean, errors))
    clean, errors = config_schema.validate_values("vpn", {"vpn.aka_k": "xyz"})
    check("schema.vpn.secret.invalid", not clean and bool(errors), (clean, errors))
    auth_opts = [o["value"] for o in vpn_fields["vpn.auth"]["options"]]
    check("schema.vpn.auth.modes", auth_opts == ["eap-aka", "psk", "cert"], auth_opts)
    check("schema.vpn.mode", [o["value"] for o in vpn_fields["vpn.mode"]["options"]]
          == ["initiator", "responder", "both"])
    clean, errors = config_schema.validate_values("vpn", {"vpn.psk": "S3cret-psk!", "vpn.auth": "psk"})
    check("schema.vpn.psk.valid", not errors and clean.get("vpn.psk") == "S3cret-psk!", (clean, errors))
    clean, errors = config_schema.validate_values("vpn", {"vpn.psk": "bad key"})
    check("schema.vpn.psk.invalid", not clean and bool(errors), (clean, errors))
    check("schema.vpn.secret.mask",
          config_schema.mask_secrets({"vpn": {"aka_k": "aa", "aka_opc": "bb", "psk": "secret",
                                              "remote_gw": "1.2.3.4"}})
          == {"vpn": {"aka_k": "", "aka_opc": "", "psk": "", "remote_gw": "1.2.3.4"}})
    kept = config_schema.merge_values({"vpn": {"aka_k": "aa", "aka_opc": "bb"}}, "vpn",
                                      {"vpn.aka_k": "", "vpn.remote_gw": "1.2.3.4"})
    check("schema.vpn.secret.keep", kept["vpn"]["aka_k"] == "aa" and kept["vpn"]["aka_opc"] == "bb")

    class _StatsDB(object):
        enabled = True

        def query(self, sql):
            return [{"severity": 3, "n": 2}, {"severity": 2, "n": 1}, {"severity": 1, "n": 4}]

    check("alert_stats.groups",
          handlers._alert_stats(_StatsDB()) == {"total": 7, "high": 2, "medium": 1, "low": 4},
          handlers._alert_stats(_StatsDB()))

    class _NoDB(object):
        enabled = False

    check("alert_stats.off",
          handlers._alert_stats(_NoDB()) == {"total": 0, "high": 0, "medium": 0, "low": 0})

    names = {u["unit"]: u.get("name") for u in web_services.services_status()}
    check("services.cn.names",
          names.get("gateway-control") == "网关主控" and names.get("mysql") == "数据库" and
          names.get("strongswan") == "组网服务" and
          names.get("gateway-mqtt-ingest") == "从机接入" and
          all(re.search(r"[\u4e00-\u9fff]", str(v or "")) for v in names.values()),
          names)

    # 3) 静态文件
    index = os.path.join(GW, "webui", "static", "index.html")
    with open(index, "r", encoding="utf-8") as f:
        html = f.read()
    check("static.index.login", "#/login" in html)
    check("static.side.version", '<span id="side-version" class="muted small">v1.3.2</span>' in html)
    side = re.search(r'<aside[^>]*id="sidebar"[^>]*>', html)
    check("static.sidebar.visible", bool(side) and "hidden" not in side.group(0),
          side.group(0) if side else "aside#sidebar missing")
    with open(os.path.join(GW, "webui", "static", "app.js"), "r", encoding="utf-8") as f:
        js = f.read()
    nav_items = len(re.findall(r'^    \{ id: "', js, re.M))
    tab_groups = js.count("tabs: [")
    check("static.nav.count", nav_items == 15, nav_items)
    check("static.nav.tabs", tab_groups == 5, tab_groups)
    check("static.tabs.container", 'id="tabs"' in html and "renderTabs" in js)
    check("static.dirty.guard", "未保存的修改" in js)
    tab_hashes = re.findall(r'\{ hash: "(#/[^"]+)"', js)
    bad = [h for h in tab_hashes if not re.match(r"^#/(config|network|detect|system)(/|$)", h)]
    check("static.tabs.dispatch", len(tab_hashes) == 17 and not bad, (len(tab_hashes), bad))
    uplink = re.search(r'id: "cfg-uplink"[\s\S]*?\] \},', js)
    check("static.nav.protocols",
          bool(uplink) and '#/config/protocols' in uplink.group(0) and
          '协议接入' in uplink.group(0))
    check("static.alerts.filter",
          bool(re.search(r"function hashPath\(\)[\s\S]*?split\(\"\?\"\)\[0\]", js)) and
          js.count('navigate("#/alerts"') >= 1 and
          'location.hash = "#/alerts"' not in js)
    check("static.alerts.clear",
          "/api/alerts/delete" in js and 'id="alerts-clear"' in js and
          "alert-pick" in js and 'roleOk(state.user.role, "admin")' in js)
    check("static.alerts.clear.confirm", "该操作不可恢复" in js)
    check("static.overview.host",
          "网关主机" in js and "主机资源" in js and "connBadge" in js and "未接入" in js)
    with open(os.path.join(GW, "webui", "static", "app.css"), "r", encoding="utf-8") as f:
        css = f.read()
    check("static.overview.charts",
          all(k in js for k in ("gaugeSvg", "slaveBars", "pieCard")) and ".gauges" in css,
          [k for k in ("gaugeSvg", "slaveBars", "pieCard") if k not in js])
    check("static.services.cn",
          all(k in js for k in ("serviceName", "serviceStateBadge", "serviceEnableBadge")) and
          "运行中" in js and "app.js?v=3.22" in html)
    names_match = re.search(r'var SERVICE_UNIT_NAMES = \{([\s\S]*?)\n  \};', js)
    js_names = dict(re.findall(r'"([a-z0-9-]+)": "([^"]+)"', names_match.group(1))) if names_match else {}
    check("static.services.cn.labels",
          js_names == web_services.UNIT_NAMES and "function unitLabel(unit)" in js,
          (js_names, web_services.UNIT_NAMES))
    check("static.services.cn.display",
          'page.restart_units.map(unitLabel).join("、")' in js and
          'muted small mono">\' + esc(s.unit)' not in js and
          "systemd：<strong>" not in js and
          "服务状态：<strong>' + esc(serviceStateText(unitState(u)))" in js and
          'modal(unitLabel(unit) + " 日志"' in js and
          '确认批量重启 " + unitLabel' in js and
          "unitLabel(b.unit)" in js and "unitLabel(r.unit)" in js and
          "unitName(r.target)" in js and
          'key === "unit" || key === "units"' in js and
          "数据来自系统服务" in js and "app.js?v=3.22" in html)
    check("static.slaves.mqtt",
          ">mqtt</option>" in js and "/slave/" in js and "/telemetry" in js and
          "MQTT 上报" in js)
    check("static.metrics.card",
          "运行指标" in js and "/api/metrics" in js and "METRICS_HELP" in js)
    check("static.backup.full",
          "全量备份" in js and "/api/system/backup" in js and "full-backup" in js)
    check("static.system.db",
          all(k in js for k in ("db-grid", "db-item", "接口目录", "迁移记录", "保留策略")) and
          "function num2" in js and "JSON.stringify(dbinfo.counts" not in js)
    check("static.detect.diag.readable",
          all(k in js for k in ("detectState", "queueHtml", "从机运行状态",
                                "cameraLiveHtml", "/api/detect/frame", "raw ? String(value)",
                                "camera-live")) and ".camera-live" in css and
          "grid-template-columns: minmax(0, 1fr) 260px" in css and
          "height: min(66vh, 680px)" in css and "object-fit: cover" in css and
          "JSON.stringify(data.state" not in js and
          "JSON.stringify(d.queue" not in js and
          "JSON.stringify({ temperature" not in js)
    check("static.detect.dual.switch",
          all(k in js for k in ("detect-enabled-switch", "camera-enabled-switch",
                                "检测已关闭", "相机已关闭", "camera_enabled !== false",
                                "cameraMetricsHtml(fresh.camera", "检测服务未运行",
                                'values["detect." + key]')) and
          "detect-toggle" not in js)
    check("static.detect.service.start_only",
          all(k in js for k in ("detect-start", "启动服务", "检测服务未运行")) and
          all(k in js for k in ("detectService", "!(detectService && running)")))
    check("static.diagnostics.readable",
          all(k in js for k in ("diag-result", "probeValuesHtml", "probeRowsHtml",
                                "showProbeResult", "批量探测结果", "单台探测结果",
                                "温度", "压力", "成功", "失败", "耗时",
                                "没有可探测的从机", "/api/diagnostics/export")) and
          "diag-log" not in js and "box.textContent = JSON.stringify(r" not in js and
          ".diag-result" in css)
    check("static.diagnostics.ping",
          all(k in js for k in ("Ping 测试", "ping-target", "diag-ping", "ping-result",
                                "/api/diagnostics/ping", "pingResultHtml", "Ping 结果",
                                "延迟（最小/平均/最大）", "没有收到回复", "IP 或主机名")) and
          "diag-ping-row" in css and "app.css?v=3.22" in html and
          "grid-column: 1 / -1" in css)
    check("static.timers.single",
          all(k in js for k in ("async function renderOverview(view, auto)",
                                "async function renderServices(view, auto)",
                                "if (!auto) {", "renderOverview(v, true)",
                                "renderServices($(\"#view\"), true)")) and
          "await renderOverview(v);" not in js and
          "renderServices(view); }" not in js)
    check("static.protocols.status",
          all(k in js for k in ("proto-status", "loadProtocolStatus", "api/protocols")) and ".proto-grid" in css)
    check("static.protocols.switch",
          all(k in js for k in ("proto-switch", "data-proto-unit", "proto-actions",
                                "保存配置", "重启已启用服务", "开关会保存启用状态")) and
          ".proto-actions" in css and "app.js?v=3.22" in html)
    check("static.audit.detail.readable",
          all(k in js for k in ("parseAuditDetail", "auditDetailHtml", "auditFieldLabel",
                                "配置同步", "已回滚", "请求数", "audit-kv")) and
          "esc(r.detail" not in js and "JSON.stringify(r.detail" not in js and
          ".audit-detail" in css)
    check("static.security.form",
          all(k in js for k in ("cfg-sec-apply", "cfg-sec-gen", "cfg-sec-upload",
                                "保存并应用安全配置", "/api/security/apply",
                                "/api/security/cert")))
    check("static.form.bool",
          ".field.check { flex-direction: row; flex-wrap: wrap;" in css and
          ".field.check > .hint { flex: 1 0 100%; padding-left: 26px;" in css and
          "flex: 0 0 auto; margin: 0;" in css and
          ".field .hint { font-size: 11.5px; color: var(--muted); white-space: pre-line;" in css and
          "app.js?v=3.22" in html)
    check("static.ota.form",
          all(k in js for k in ("renderOta", "ota-upload", "ota-rollback",
                                "OTA 升级", "/api/ota/upload", "/api/ota/rollback",
                                "16 * 1024 * 1024", "升级包超过 16 MB")) and
          "#/ota" in js)
    check("static.vpn.form",
          all(k in js for k in ("renderVpnConfig", "data-vpn-auth", "vpn-cert-upload",
                                "vpn-cert-generate", "保存并切换", "vpn-status",
                                "vpn-save", "vpn-dry")) and
          ".vpn-auth" in css and ".vpn-certs" in css)
    for name in ("app.js", "app.css"):
        path = os.path.join(GW, "webui", "static", name)
        check("static.%s" % name, os.path.getsize(path) > 1000,
              os.path.getsize(path) if os.path.exists(path) else 0)
        with open(path, "rb") as f:
            check("static.%s.lf" % name, b"\r\n" not in f.read())

    # 4) HTTP smoke（database.enabled=false）
    server = webapp.GatewayServer("127.0.0.1", 0, cfg_path)
    port = server.httpd.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % port
    try:
        code, raw, _ = http(base + "/")
        check("http.root=200", code == 200, code)
        check("http.root.has_login", "#/login" in raw.decode("utf-8", "replace"))
        code, raw, _ = http(base + "/api/health")
        payload = json.loads(raw.decode("utf-8"))
        check("http.health", code == 200 and payload["ok"] is True and payload["data"]["status"] == "ok", raw[:200])
        code, raw, _ = http(base + "/api/me")
        check("http.no_session=401", code == 401, code)
        code, raw, _ = http(base + "/api/config")
        check("http.config.no_session=401", code == 401, code)
        code, raw, _ = http(base + "/api/nope")
        check("http.unknown=404", code == 404, code)
        code, raw, _ = http(base + "/api/config/save", method="POST", body={"page": "gateway", "values": {}})
        check("http.csrf.no_session=401", code == 401, code)
        code, raw, _ = http(base + "/api/board/bootstrap")
        check("http.board.no_header=401", code == 401, code)
        code, raw, _ = http(base + "/api/board/bootstrap", headers={"X-GW-Board": "1"})
        payload = json.loads(raw.decode("utf-8"))
        check("http.board.loopback=200",
              code == 200 and payload.get("ok") is True and payload["data"]["device"].get("id"),
              raw[:200])
        check("http.board.pin_unset",
              payload["data"]["pin"].get("enabled") is False
              and payload["data"]["pin"].get("view_required") is False,
              payload["data"].get("pin"))
        check("http.board.host",
              bool((payload["data"].get("host") or {}).get("hostname"))
              and "disk" in (payload["data"].get("host") or {}),
              payload["data"].get("host"))
        code_n, _, _ = http(base + "/api/board/bootstrap", method="POST",
                            body={"settings": {}})
        code, raw, _ = http(base + "/api/board/bootstrap", method="POST",
                            body={"settings": {}}, headers={"X-GW-Board": "1"})
        payload = json.loads(raw.decode("utf-8"))
        check("http.board.settings_post",
              code_n == 401 and code == 200 and payload.get("ok") is True
              and payload["data"].get("changed") == [], (code_n, raw[:200]))
        code, raw, _ = http(base + "/api/board/pin/verify", method="POST",
                            body={"pin": "1234"}, headers={"X-GW-Board": "1"})
        payload = json.loads(raw.decode("utf-8"))
        check("http.pin.unset_passthrough",
              code == 200 and payload["data"].get("enabled") is False, raw[:200])
        code, raw, _ = http(base + "/api/board/pin/verify", method="POST",
                            body={"pin": "1234"})
        check("http.pin.no_header=401", code == 401, code)
        code, raw, _ = http(base + "/api/system/hmi-pin", method="PUT",
                            body={"action": "set", "pin": "2468"})
        check("http.hmi_pin.no_session=401", code == 401, code)
        code, raw, _ = http(base + "/static/index.html")
        check("http.static=200", code == 200 and b"RK3588" in raw, code)
        code, raw, _ = http(base + "/static/../../config.yaml")
        check("http.traversal", code in (403, 404), code)
        code, raw, _ = http(base + "/metrics")
        check("http.metrics.disabled=404", code == 404, code)
        with open(cfg_path, "r", encoding="utf-8") as f:
            cur = yaml.safe_load(f)
        cur.setdefault("security", {})["metrics_enabled"] = True
        cur["security"]["metrics_token"] = "p3-test-token"
        with open(cfg_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(cur, f, allow_unicode=True, sort_keys=False)
        code, raw, _ = http(base + "/metrics")
        check("http.metrics.token_required=401", code == 401, code)
        code, raw, _ = http(base + "/metrics", headers={"Authorization": "Bearer p3-test-token"})
        check("http.metrics.ok", code == 200 and b"gateway_info" in raw, (code, raw[:120]))
        code, raw, _ = http(base + "/api/config", method="DELETE")
        check("http.method=405", code == 405, code)
    finally:
        server.shutdown()
        thread.join(timeout=3)

    # 5) 配置保存（直接调用 handler, 绕过会话）
    ctx = Ctx(cfg_path, {})
    ctx.body = {"page": "gateway", "values": {"gateway.site": "test-site"}}
    res = handlers.config_validate(ctx)
    check("config.validate.ok", res.get("valid") is True and not res.get("errors"), res)
    ctx.body = {"page": "polling", "values": {"modbus.poll_interval": 0}}
    res = handlers.config_validate(ctx)
    check("config.validate.bad", res.get("valid") is False and res.get("errors"), res)
    ctx.body = {"page": "gateway", "values": {"gateway.site": "test-site"}}
    res = handlers.config_save(ctx)
    with open(cfg_path, "r", encoding="utf-8") as f:
        saved = yaml.safe_load(f)
    check("config.save.value", saved["gateway"]["site"] == "test-site", saved.get("gateway"))
    check("config.save.backup", res.get("backup") and os.path.isfile(
        os.path.join(os.environ["GATEWAY_BACKUP_DIR"], res["backup"])), res.get("backup"))
    check("config.save.restart", "gateway-control" in (res.get("restart_units") or []), res.get("restart_units"))
    ctx.body = {"page": "slaves", "values": {"slaves": [
        {"id": "slave-1", "name": "主", "mode": "tcp", "host": "127.0.0.1", "port": 5020, "unit_id": 1}]}}
    res = handlers.config_save(ctx)
    with open(cfg_path, "r", encoding="utf-8") as f:
        saved = yaml.safe_load(f)
    check("config.save.slaves", saved["modbus"]["slaves"][0]["port"] == 5020, saved.get("modbus"))
    ctx.body = {"page": "rules", "values": {"rules": [
        {"name": "高温", "type": "threshold", "register": "temperature", "op": ">", "value": 65, "level": "L1"},
        {"name": "连续NG", "type": "ng_consecutive", "window": 3, "level": "L2"}]}}
    handlers.config_save(ctx)
    with open(cfg_path, "r", encoding="utf-8") as f:
        saved = yaml.safe_load(f)
    check("config.save.rules", saved["rules"][0]["value"] == 65, saved.get("rules"))
    ctx.body = {"page": "mqtt", "values": {
        "mqtt.qos": "1", "mqtt.ingest_enabled": False, "mqtt.offline_timeout": 300}}
    res = handlers.config_save(ctx)
    with open(cfg_path, "r", encoding="utf-8") as f:
        saved = yaml.safe_load(f)
    check("config.save.mqtt",
          saved["mqtt"]["qos"] == 1 and saved["mqtt"]["ingest_enabled"] is False and
          saved["mqtt"]["offline_timeout"] == 300 and
          "gateway-uplink" in (res.get("restart_units") or []) and
          "gateway-mqtt-ingest" in (res.get("restart_units") or []),
          (saved.get("mqtt"), res.get("restart_units")))

    ctx.body = {"page": "security", "values": {
        "security.web.enabled": False, "security.alert.webhook_url": "http://127.0.0.1:9/hook",
        "security.alert.min_severity": 2, "security.alert.timeout": 3,
        "security.network.business_if": "eth1", "security.network.business_cidrs": "192.168.30.0/24",
        "security.network.forward_whitelist_enabled": False,
        "security.network.forward_whitelist": "192.168.10.46, 192.168.20.0/24"}}
    res = handlers.config_save(ctx)
    with open(cfg_path, "r", encoding="utf-8") as f:
        saved = yaml.safe_load(f)
    check("config.save.security",
          saved["security"]["alert"]["min_severity"] == 2 and
          saved["security"]["alert"]["webhook_url"].endswith("/hook") and
          saved["security"]["network"]["business_if"] == "eth1" and
          saved["security"]["network"]["business_cidrs"] == "192.168.30.0/24" and
          saved["security"]["network"]["forward_whitelist_enabled"] is False and
          saved["security"]["network"]["forward_whitelist"] == "192.168.10.46, 192.168.20.0/24" and
          "gateway-web" in (res.get("restart_units") or []),
          (saved.get("security"), res.get("restart_units")))

    ctx.body = {"page": "polling", "values": {
        "control.safe_level": 7, "control.safe_write_on_exit": True,
        "control.heartbeat_register": 9, "control.heartbeat_period": 3}}
    res = handlers.config_save(ctx)
    with open(cfg_path, "r", encoding="utf-8") as f:
        saved = yaml.safe_load(f)
    check("config.save.control",
          saved["control"]["safe_level"] == 7 and saved["control"]["safe_write_on_exit"] is True and
          saved["control"]["heartbeat_register"] == 9 and
          "gateway-control" in (res.get("restart_units") or []),
          (saved.get("control"), res.get("restart_units")))

    # 5.3) 协议服务开关：写 enabled、启停 unit、启动失败回滚（stub systemd）
    orig_start = handlers.S.start_unit
    orig_stop = handlers.S.stop_unit
    orig_status = handlers.S.unit_status
    calls = []
    states = {}

    def _fake_start(unit):
        calls.append(("start", unit))
        if states.get(unit) != "fail":
            states[unit] = "active"
        return {"unit": unit, "ok": True, "active": states.get(unit, "inactive"),
                "enabled": "enabled", "message": "fake"}

    def _fake_stop(unit):
        calls.append(("stop", unit))
        if states.get(unit) != "fail":
            states[unit] = "inactive"
        return {"unit": unit, "ok": True, "active": states.get(unit, "inactive"),
                "enabled": "enabled", "message": "fake"}

    def _fake_status(unit):
        return {"unit": unit, "name": unit, "active": states.get(unit, "inactive"),
                "enabled": "enabled", "error": ""}

    handlers.S.start_unit = _fake_start
    handlers.S.stop_unit = _fake_stop
    handlers.S.unit_status = _fake_status
    try:
        res = handlers._service_toggle(ctx, "gateway-modbus-slave", True)
        with open(cfg_path, "r", encoding="utf-8") as f:
            cur_on = yaml.safe_load(f)
        on_ok = (res.get("ok") is True and res.get("config_synced") is True
                 and cur_on["protocols"]["modbus_slave"]["enabled"] is True
                 and ("start", "gateway-modbus-slave") in calls)
        res = handlers._service_toggle(ctx, "gateway-modbus-slave", False)
        with open(cfg_path, "r", encoding="utf-8") as f:
            cur_off = yaml.safe_load(f)
        off_ok = (res.get("ok") is True and res.get("config_synced") is True
                  and cur_off["protocols"]["modbus_slave"]["enabled"] is False
                  and ("stop", "gateway-modbus-slave") in calls)
        states["gateway-opcua"] = "fail"
        try:
            handlers._service_toggle(ctx, "gateway-opcua", True)
            fail_ok = False
            fail_detail = "no raise"
        except handlers.ApiError as exc:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cur_fail = yaml.safe_load(f)
            detail = exc.extra.get("result") or {}
            fail_ok = (exc.code == "SERVICE_ACTION_FAILED"
                       and detail.get("config_rolled_back") is True
                       and detail.get("config_synced") is False
                       and cur_fail["protocols"]["opcua"]["enabled"] is False
                       and ("stop", "gateway-opcua") in calls)
            fail_detail = detail
        check("protocols.toggle.flow", on_ok and off_ok and fail_ok,
              {"on": on_ok, "off": off_ok, "fail": fail_ok, "detail": fail_detail})
    finally:
        handlers.S.start_unit = orig_start
        handlers.S.stop_unit = orig_stop
        handlers.S.unit_status = orig_status

    # 5.4) VPN dry-run / 校验失败（monkeypatch 外部脚本）
    from webui import vpn_apply as vpn_mod
    orig_run = handlers.VPN.run_apply
    seen = {}

    def _fake_run(cfg, dry_run=False, **kwargs):
        seen["dry_run"] = dry_run
        return {"ok": True, "dry_run": dry_run, "exit_code": 0,
                "elapsed_ms": 3, "output": "DRY_RUN ok\n"}

    handlers.VPN.run_apply = _fake_run
    try:
        ctx.body = {"dry_run": True}
        res = handlers.vpn_apply_endpoint(ctx)
        check("vpn.apply.dry", res.get("ok") is True and res.get("dry_run") is True and
              seen.get("dry_run") is True, res)
    finally:
        handlers.VPN.run_apply = orig_run

    def _bad_run(cfg, dry_run=False, **kwargs):
        raise vpn_mod.VpnApplyError("缺少 AKA_K", "vpn.aka_k")

    handlers.VPN.run_apply = _bad_run
    try:
        ctx.body = {"dry_run": False}
        try:
            handlers.vpn_apply_endpoint(ctx)
            check("vpn.apply.invalid", False, "no raise")
        except handlers.ApiError as exc:
            check("vpn.apply.invalid", exc.code == "VPN_APPLY_INVALID" and
                  exc.fields == ["vpn.aka_k"], (exc.code, exc.fields))
    finally:
        handlers.VPN.run_apply = orig_run

    # 5.5) PIN（直接调模块；文件落在临时目录）
    import hmi_pin as PIN
    st = PIN.set_pin("2468")
    check("pin.set", st.get("enabled") is True, st)
    st = PIN.verify("2468")
    check("pin.verify.ok", st.get("enabled") is True, st)
    try:
        PIN.verify("000000")
        check("pin.verify.bad", False, "no raise")
    except PIN.PinError as exc:
        check("pin.verify.bad",
              exc.code == "PIN_WRONG" and "attempts_left" in exc.extra,
              "%s %s" % (exc.code, exc.extra))
    st = PIN.clear_pin("2468")
    check("pin.clear", st.get("enabled") is False, st)

    # 5.6) 配置缓存：同一 mtime/size 复用，返回深拷贝；文件更新后刷新
    cache_path = os.path.join(tmp, "cache-config.yaml")
    with open(cache_path, "w", encoding="utf-8") as f:
        yaml.safe_dump({"probe": {"value": 1}}, f)
    c1 = webapp._load_config_cached(cache_path)
    c1["probe"]["value"] = 99
    c2 = webapp._load_config_cached(cache_path)
    st = os.stat(cache_path)
    with open(cache_path, "w", encoding="utf-8") as f:
        yaml.safe_dump({"probe": {"value": 2}}, f)
    os.utime(cache_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1000000000))
    c3 = webapp._load_config_cached(cache_path)
    check("config.cache", c2["probe"]["value"] == 1 and c3["probe"]["value"] == 2,
          (c2, c3))

    # 5.7) 会话 last_seen 写库节流：10 秒内重复请求不重复 UPDATE
    import auth as A
    from datetime import datetime, timedelta

    class _SessDb(object):
        def __init__(self, last_seen):
            self.calls = []
            self.row = {
                "sid": "s1", "csrf_token": "c1",
                "expires_at": A.now_str(A.now() + timedelta(hours=1)),
                "last_seen_at": A.now_str(last_seen),
                "user_id": 1, "username": "tester", "display_name": "测试",
                "role": "admin", "disabled": 0, "must_change_password": 0,
            }

        def query_one(self, sql, args=None):
            return self.row

        def execute(self, sql, args=None):
            self.calls.append(sql)
            return 1

    recent = _SessDb(A.now() - timedelta(seconds=2))
    stale = _SessDb(A.now() - timedelta(seconds=30))
    s_recent = A.get_session(recent, "s1")
    s_stale = A.get_session(stale, "s1")
    check("auth.session.touch_throttle",
          bool(s_recent) and bool(s_stale) and len(recent.calls) == 0 and
          len(stale.calls) == 1 and "UPDATE sessions SET last_seen_at" in stale.calls[0],
          (recent.calls, stale.calls))

    shutil.rmtree(tmp, ignore_errors=True)
    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        print("FAILED: " + ", ".join(FAIL))
        return 1
    print("OK webui_selftest passed=%d" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
