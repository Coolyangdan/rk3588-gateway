#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP API 实现（49 条路由 + 板端 bootstrap 的 GET 变体）。

路由键与 `api_registry.API_ROUTES` 的 (method, path) 一一对应；
app.py 负责匹配、会话/CSRF/权限、包络与审计落库。
"""
import datetime
import base64
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time

import yaml

import auth as A
import hmi_pin as PIN
from api_registry import API_ROUTES, catalog_rows, sync_catalog
from common import (BACKUP_DIR, SEVERITY_NAMES, STATE_PATH, app_version, load_config,
                    read_image_release, read_state, severity_int, severity_name)
from db import get_database, load_db_config
import modbus_map as MM
import audit_chain as AC
import maintenance as MAINT
from camera import camera_frame_path, frame_fresh

try:  # 作为包导入（tools 里 from webui import handlers）
    from . import security_apply as SEC
    from . import network_apply as NET
    from . import services as S
    from . import diagnostics as D
    from . import fleet as F
    from . import ota as OTA
    from . import metrics as MET
    from . import vpn_apply as VPN
    from . import vpn_certs as VPN_CERTS
    from . import vpn_switch as VPN_SWITCH
    from .config_schema import get_path, set_path, merge_values, pages, restart_units, \
        validate_values, mask_secrets
except ImportError:  # 作为脚本运行（python webui/app.py）
    import security_apply as SEC
    import network_apply as NET
    import services as S
    import diagnostics as D
    import fleet as F
    import ota as OTA
    import metrics as MET
    import vpn_apply as VPN
    import vpn_certs as VPN_CERTS
    import vpn_switch as VPN_SWITCH
    from config_schema import get_path, set_path, merge_values, pages, restart_units, \
        validate_values, mask_secrets

CONFIG_PATH = os.environ.get("GATEWAY_CONFIG", "/etc/gateway/config.yaml")
BOARD_HEADER = "X-GW-Board"
RANK = {"viewer": 1, "engineer": 2, "admin": 3}

# 板端只读白名单：回环 + X-GW-Board 头，仅这些路由免登录
BOARD_ROUTES = {
    ("GET", "/api/health"), ("GET", "/api/version"),
    ("GET", "/api/board/bootstrap"), ("POST", "/api/board/bootstrap"),
    ("POST", "/api/board/pin/verify"),
    ("GET", "/api/overview"), ("GET", "/api/slaves"),
    ("GET", "/api/slaves/{id}"), ("GET", "/api/slaves/{id}/history"),
    ("GET", "/api/alerts"), ("GET", "/api/config"),
    ("GET", "/api/config/schema"), ("GET", "/api/services"),
    ("GET", "/api/services/{unit}/logs"), ("GET", "/api/queue"),
    ("GET", "/api/system"), ("GET", "/api/system/db"),
    ("GET", "/api/network"), ("GET", "/api/vpn"),
    ("GET", "/api/vpn/catalog"), ("GET", "/api/detect"),
}
# 强制改密时仍允许的接口
MUST_CHANGE_ALLOW = {
    ("GET", "/api/me"), ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/change-password"), ("GET", "/api/health"),
    ("GET", "/api/version"),
}

ROUTES = []


class ApiError(Exception):
    def __init__(self, code, message, status=400, fields=None, extra=None):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.status = status
        self.fields = fields or []
        self.extra = extra or {}


class FilePayload(object):
    def __init__(self, path, content_type):
        self.path = path
        self.content_type = content_type


def route(method, path):
    def deco(func):
        ROUTES.append({"method": method, "path": path, "handler": func,
                       "permission": _permission(method, path)})
        return func
    return deco


_PERMISSION = {}
for _row in API_ROUTES:
    _PERMISSION[(_row["method"], _row["path"])] = _row.get("permission", "admin")
    _PERMISSION.setdefault((_row["method"], _row["path"]), "admin")


def _permission(method, path):
    if (method, path) in (("GET", "/api/board/bootstrap"), ("POST", "/api/board/bootstrap")):
        return "board"
    # 板端 HMI 只带 X-GW-Board，不带浏览器会话；检测状态与实时帧对回环板端放行，
    # 浏览器仍按 viewer 会话校验。
    if method == "GET" and path in ("/api/detect", "/api/detect/frame"):
        return "board_or_viewer"
    return _PERMISSION.get((method, path), "admin")


# ---------------- 小工具 ----------------
def _now_iso():
    return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _q_int(value, default, low, high):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _state():
    try:
        return read_state()
    except Exception:
        return {}


def _slave_defs(cfg):
    modbus = (cfg or {}).get("modbus") or {}
    slaves = modbus.get("slaves")
    if isinstance(slaves, list) and slaves:
        out = []
        for i, item in enumerate(slaves):
            item = dict(item or {})
            item.setdefault("id", "slave-%d" % (i + 1))
            item.setdefault("name", item["id"])
            item.setdefault("mode", modbus.get("mode", "tcp"))
            item.setdefault("unit_id", modbus.get("unit_id", 1))
            item.setdefault("regs", modbus.get("regs") or {})
            item["enabled"] = bool(item.get("enabled", True))
            out.append(item)
        return out
    return [{
        "id": "slave-1", "name": "主从机", "mode": modbus.get("mode", "tcp"),
        "host": modbus.get("host"), "port": modbus.get("port"),
        "device": modbus.get("device"), "baudrate": modbus.get("baudrate"),
        "unit_id": modbus.get("unit_id", 255), "regs": modbus.get("regs") or {},
        "enabled": True,
    }]


def _merge_slave(defn, state):
    sid = defn["id"]
    rt = {}
    all_rt = state.get("slaves") if isinstance(state.get("slaves"), dict) else {}
    if sid in all_rt and isinstance(all_rt[sid], dict):
        rt = all_rt[sid]
    elif sid == "slave-1" and "temperature" in state:
        rt = state
    out = dict(defn)
    for key in ("online", "temperature", "pressure", "level", "alarms", "ts",
                "last_ts", "error"):
        if key in rt:
            out[key] = rt[key]
    if "online" not in out:
        out["online"] = bool(out.get("last_ts"))
    if not out.get("last_ts"):
        out["last_ts"] = out.get("ts")
    out["connection"] = S.slave_connection(out)
    return out


def _db_or_503(ctx):
    db = ctx.database()
    if not db or not db.enabled:
        raise ApiError("DB_UNAVAILABLE", "数据库不可用，历史/账号功能暂不可用", 503)
    return db


def _load_cfg(ctx):
    try:
        return load_config(ctx.config_path)
    except Exception as exc:
        raise ApiError("CONFIG_INVALID", "配置读取失败: %s" % exc, 500)


def _backup_dir():
    return os.environ.get("GATEWAY_BACKUP_DIR", BACKUP_DIR)


def _backup_config(ctx):
    target = os.path.join(_backup_dir(), "config-%s.yaml" % time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.copy2(ctx.config_path, target)
    return target


def _write_config(ctx, cfg):
    text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, default_flow_style=False)
    tmp = ctx.config_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, ctx.config_path)
    try:
        os.chmod(ctx.config_path, 0o600)
    except OSError:
        pass


def _audit(ctx, action, **kwargs):
    try:
        if ctx.db:
            A.audit(ctx.db, action, user_id=ctx.user_id, username=ctx.username,
                    ip=ctx.ip, request_id=ctx.request_id, **kwargs)
    except Exception:
        pass


def _user_row(user):
    if not user:
        return None
    keep = ("id", "username", "display_name", "role", "must_change_password",
            "disabled", "failed_attempts", "locked_until", "last_login_at",
            "created_at", "updated_at")
    return dict((k, user.get(k)) for k in keep if k in user)


def _limit(ctx, default=50, high=500):
    return _q_int(ctx.query.get("limit"), default, 1, high)


def _offset(ctx):
    return _q_int(ctx.query.get("offset"), 0, 0, 1000000)


def _alert_ids(body, limit=1000, noun="删除"):
    """校验并规整批量操作的 ids：非空数组、正整数（或纯数字字符串）、去重保序。"""
    if not isinstance(body, dict):
        raise ApiError("VALIDATION_FAILED", "请求体必须是 JSON 对象", 400, fields=["body"])
    raw = body.get("ids")
    if not isinstance(raw, list) or not raw:
        raise ApiError("VALIDATION_FAILED", "ids 必须是非空数组", 400, fields=["ids"])
    if len(raw) > limit:
        raise ApiError("VALIDATION_FAILED", "单次最多%s %d 条" % (noun, limit), 400,
                       fields=["ids"])
    ids = []
    for value in raw:
        if isinstance(value, bool):
            raise ApiError("VALIDATION_FAILED", "ids 只能包含正整数", 400, fields=["ids"])
        if isinstance(value, int):
            n = value
        elif isinstance(value, str) and value.strip().isdigit():
            n = int(value.strip())
        else:
            raise ApiError("VALIDATION_FAILED", "ids 只能包含正整数", 400, fields=["ids"])
        if n <= 0:
            raise ApiError("VALIDATION_FAILED", "ids 只能包含正整数", 400, fields=["ids"])
        if n not in ids:
            ids.append(n)
    return ids


# ================= 5.1 公共 / 会话 =================
@route("GET", "/api/health")
def health(ctx):
    db = get_database(ctx.cfg)
    info = {"status": "ok", "time": _now_iso(), "uptime_s": int(time.time() - ctx.started)}
    if db.enabled:
        ok, detail = db.healthy()
        info["db"] = {"ok": bool(ok), "detail": detail}
    else:
        info["db"] = {"ok": False, "detail": db.unavailable_reason()}
    return info


@route("GET", "/api/version")
def version(ctx):
    return {"version": app_version(), "python": ctx.python, "image": read_image_release(),
            "started_at": ctx.started_iso}


@route("POST", "/api/auth/login")
def login(ctx):
    body = ctx.body or {}
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    db = _db_or_503(ctx)
    user = A.authenticate(db, username, password, ip=ctx.ip)
    sess = A.create_session(db, user["id"], ip=ctx.ip,
                            user_agent=ctx.handler.headers.get("User-Agent"))
    ctx.set_cookie(sess["sid"])
    return {"user": _user_row(user), "csrf_token": sess["csrf_token"],
            "expires_at": sess["expires_at"],
            "must_change_password": bool(user.get("must_change_password"))}


@route("POST", "/api/auth/logout")
def logout(ctx):
    if ctx.session:
        A.delete_session(ctx.database(), ctx.session["sid"])
    ctx.clear_cookie()
    return {"logged_out": True}


@route("POST", "/api/auth/change-password")
def change_password(ctx):
    body = ctx.body or {}
    if not ctx.session:
        raise ApiError("AUTH_REQUIRED", "请先登录", 401)
    A.change_password(ctx.database(), ctx.session["user_id"],
                      body.get("old_password") or "", body.get("new_password") or "")
    _audit(ctx, "auth.change_password")
    return {"changed": True}


@route("GET", "/api/me")
def me(ctx):
    return {"user": _user_row(ctx.user), "csrf_token": ctx.session.get("csrf_token"),
            "expires_at": ctx.session.get("expires_at"), "role": ctx.role}


# ================= 5.2 板端 =================
@route("GET", "/api/board/bootstrap")
@route("POST", "/api/board/bootstrap")
def board_bootstrap(ctx):
    if ctx.method == "POST":
        return _board_settings(ctx)
    cfg = _load_cfg(ctx)
    db = get_database(cfg)
    alerts = []
    if db.enabled:
        try:
            alerts = db.query(
                "SELECT a.id, a.rule_name, a.level, a.severity, a.message, a.value, a.ts "
                "FROM alerts a WHERE a.acknowledged_at IS NULL "
                "ORDER BY a.id DESC LIMIT 20")
        except Exception:
            alerts = []
    slaves = [_merge_slave(d, _state()) for d in _slave_defs(cfg)]
    workers = [u for u in S.services_status() if u["unit"].startswith("gateway-")]
    return {"device": {"id": (cfg.get("gateway") or {}).get("device_id"),
                       "site": (cfg.get("gateway") or {}).get("site"),
                       "time": _now_iso()},
            "slaves": slaves,
            "host": S.host_summary(),
            "alerts": alerts,
            "services": workers,
            "db": {"ok": bool(db.enabled), "detail": db.unavailable_reason()},
            "pin": PIN.status(),
            "config": {"modbus": cfg.get("modbus"), "detect": cfg.get("detect"),
                       "rules": cfg.get("rules"), "gateway": cfg.get("gateway")}}


def _pin_error(exc):
    """PinError → ApiError：attempts_left / locked_until 并入 error 对象。"""
    extra = dict(exc.extra or {})
    fields = extra.pop("fields", None)
    return ApiError(exc.code, exc.message, exc.status, fields=fields, extra=extra)


@route("POST", "/api/board/pin/verify")
def board_pin_verify(ctx):
    """板端 HMI PIN 解锁校验（回环 + 板端头，免登录）。"""
    body = ctx.body or {}
    try:
        st = PIN.verify(body.get("pin"))
    except PIN.PinError as exc:
        _audit(ctx, "hmi.pin.verify", result="denied",
               detail={"code": exc.code})
        raise _pin_error(exc)
    _audit(ctx, "hmi.pin.verify")
    return st


def _ack_alerts(db, ids, by="board"):
    """把 ids 中尚未确认的报警标记为已确认，返回实际更新行数。"""
    ids = [int(value) for value in ids]
    if not ids:
        return 0
    placeholders = ",".join(["%s"] * len(ids))
    return db.execute(
        "UPDATE alerts SET acknowledged_at=NOW(), acknowledged_by=%s "
        "WHERE id IN (" + placeholders + ") AND acknowledged_at IS NULL",
        (by,) + tuple(ids))


def _config_flag(value, default=True):
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value) if value is not None else bool(default)


def _board_settings(ctx):
    body = ctx.body or {}
    settings = body.get("settings") or {}
    if not isinstance(settings, dict):
        raise ApiError("BAD_REQUEST", "settings 必须是对象", 400)
    allowed = {"poll_interval", "temperature_high", "ng_window",
               "detect_enabled", "camera_enabled", "conf_thres"}
    bad = [k for k in settings if k not in allowed]
    if bad:
        raise ApiError("FORBIDDEN", "板端不可修改字段: %s" % ", ".join(bad), 403,
                       fields=bad)
    cfg = _load_cfg(ctx)
    changed = []
    if "poll_interval" in settings:
        v = float(settings["poll_interval"])
        if not 0.2 <= v <= 60:
            raise ApiError("CONFIG_INVALID", "轮询间隔需在 0.2~60 秒", 400,
                           fields=["poll_interval"])
        if float((cfg.get("modbus") or {}).get("poll_interval", 1.0)) != v:
            cfg.setdefault("modbus", {})["poll_interval"] = v
            changed.append("modbus.poll_interval")
    rules = cfg.get("rules") or []
    for rule in rules:
        if "temperature_high" in settings and rule.get("register") == "temperature" \
                and rule.get("type") == "threshold" and rule.get("op") == ">":
            val = float(settings["temperature_high"])
            if not -50 <= val <= 200:
                raise ApiError("CONFIG_INVALID", "温度阈值超范围", 400,
                               fields=["temperature_high"])
            if rule.get("value") != val:
                rule["value"] = val
                changed.append("rules.temperature_high")
        if "ng_window" in settings and rule.get("type") == "ng_consecutive":
            w = int(settings["ng_window"])
            if not 1 <= w <= 100:
                raise ApiError("CONFIG_INVALID", "连续 NG 窗口需在 1~100", 400,
                               fields=["ng_window"])
            if rule.get("window") != w:
                rule["window"] = w
                changed.append("rules.ng_window")
    detect_cfg = cfg.setdefault("detect", {})
    if "detect_enabled" in settings:
        want = bool(settings["detect_enabled"])
        if _config_flag(detect_cfg.get("enabled"), True) != want:
            detect_cfg["enabled"] = want
            changed.append("detect.enabled")
    if "camera_enabled" in settings:
        want = bool(settings["camera_enabled"])
        if _config_flag(detect_cfg.get("camera_enabled"), True) != want:
            detect_cfg["camera_enabled"] = want
            changed.append("detect.camera_enabled")
    if "conf_thres" in settings:
        v = float(settings["conf_thres"])
        if not 0.05 <= v <= 0.99:
            raise ApiError("CONFIG_INVALID", "置信度需在 0.05~0.99", 400,
                           fields=["conf_thres"])
        try:
            old_conf = float(detect_cfg.get("conf_thres"))
        except (TypeError, ValueError):
            old_conf = None
        if old_conf != v:
            detect_cfg["conf_thres"] = v
            changed.append("detect.conf_thres")
    if changed:
        _backup_config(ctx)
        _write_config(ctx, cfg)
        units = []
        if any(k.startswith("modbus") or k.startswith("rules") for k in changed):
            units.append("gateway-control")
            try:
                S.restart_unit("gateway-control")
            except Exception as exc:
                ctx.log("板端重启 gateway-control 失败: %s" % exc)
        if any(k.startswith("detect.") for k in changed):
            want_enabled = _config_flag(detect_cfg.get("enabled"), True)
            want_camera = _config_flag(detect_cfg.get("camera_enabled"), True)
            try:
                st = S.unit_status("gateway-detect")
                if st.get("active") == "active":
                    units.append("gateway-detect")
                    S.restart_unit("gateway-detect")
                elif want_enabled or want_camera:
                    units.append("gateway-detect.start")
                    S.start_unit("gateway-detect")
            except Exception as exc:
                ctx.log("板端应用 gateway-detect 开关失败: %s" % exc)
        _audit(ctx, "board.settings", target=",".join(changed),
               detail={"changed": changed, "units": units})
    acked = 0
    ids = body.get("ack") or []
    if ids:
        db = get_database(cfg)
        if db.enabled:
            clean = []
            for value in ids:
                try:
                    clean.append(int(value))
                except (TypeError, ValueError):
                    continue
            acked = _ack_alerts(db, clean)
    return {"changed": changed, "acked": acked}


@route("POST", "/api/board/alerts/ack")
def board_alerts_ack(ctx):
    """板端 HMI 批量确认报警：只更新勾选且未确认的记录，写审计。"""
    db = _db_or_503(ctx)
    ids = _alert_ids(ctx.body, limit=200, noun="确认")
    acked = _ack_alerts(db, ids)
    _audit(ctx, "board.alerts.ack", target="alerts",
           detail={"requested": len(ids), "acked": acked})
    return {"requested": len(ids), "acked": acked}


@route("POST", "/api/board/alerts/delete")
def board_alerts_delete(ctx):
    """板端 HMI 批量清除报警：只删勾选 id，返回实际删除数并写审计。"""
    db = _db_or_503(ctx)
    ids = _alert_ids(ctx.body, limit=200, noun="清除")
    placeholders = ",".join(["%s"] * len(ids))
    deleted = db.execute("DELETE FROM alerts WHERE id IN (%s)" % placeholders, tuple(ids))
    _audit(ctx, "board.alerts.delete", target="alerts",
           detail={"requested": len(ids), "deleted": deleted})
    return {"requested": len(ids), "deleted": deleted}


# ================= 5.3 总览 / 从机 / 报警 =================
def _alert_stats(db):
    """未确认报警按 severity 聚合；DB 不可用或查询失败时返回全零。"""
    stats = {"total": 0, "high": 0, "medium": 0, "low": 0}
    if not getattr(db, "enabled", False):
        return stats
    try:
        rows = db.query("SELECT severity, COUNT(*) AS n FROM alerts "
                        "WHERE acknowledged_at IS NULL AND cleared_at IS NULL "
                        "GROUP BY severity")
    except Exception:
        return stats
    for row in rows:
        n = int((row or {}).get("n") or 0)
        sev = severity_int((row or {}).get("severity"), 2)
        stats["total"] += n
        stats[{3: "high", 2: "medium"}.get(sev, "low")] += n
    return stats


@route("GET", "/api/overview")
def overview(ctx):
    cfg = _load_cfg(ctx)
    db = get_database(cfg)
    counts, dbs, recent = {}, {"ok": False, "detail": db.unavailable_reason()}, []
    if db.enabled:
        try:
            counts = db.table_counts()
            ok, detail = db.healthy()
            dbs = {"ok": bool(ok), "detail": detail}
            recent = db.query(
                "SELECT id, slave_id, temperature, pressure, level, ts "
                "FROM slave_history ORDER BY id DESC LIMIT 10")
        except Exception as exc:
            dbs = {"ok": False, "detail": str(exc)}
    alert_stats = _alert_stats(db)
    state = _state()
    slaves = [_merge_slave(d, state) for d in _slave_defs(cfg)]
    online = sum(1 for s in slaves if s.get("online"))
    queue = S.queue_stats((cfg.get("storage") or {}).get("db_path"))
    return {"device": {"id": (cfg.get("gateway") or {}).get("device_id"),
                       "site": (cfg.get("gateway") or {}).get("site"),
                       "image": read_image_release()},
            "time": _now_iso(), "slaves": slaves,
            "host": S.host_summary(),
            "slaves_total": len(slaves), "slaves_online": online,
            "db": dbs, "counts": counts, "recent": recent,
            "queue": queue, "services": S.services_status(),
            "alert_stats": alert_stats,
            "vpn": S.vpn_status(cfg)}


@route("GET", "/api/slaves")
def slaves_list(ctx):
    cfg = _load_cfg(ctx)
    state = _state()
    return {"items": [_merge_slave(d, state) for d in _slave_defs(cfg)]}


@route("GET", "/api/slaves/{id}")
def slave_detail(ctx, id):
    cfg = _load_cfg(ctx)
    for defn in _slave_defs(cfg):
        if defn["id"] == id:
            item = _merge_slave(defn, _state())
            item["regs"] = defn.get("regs") or {}
            item["poll_interval"] = (cfg.get("modbus") or {}).get("poll_interval")
            return item
    raise ApiError("SLAVE_NOT_FOUND", "从机不存在: %s" % id, 404)


@route("GET", "/api/slaves/{id}/history")
def slave_history(ctx, id):
    cfg = _load_cfg(ctx)
    db = _db_or_503(ctx)
    ids = [d["id"] for d in _slave_defs(cfg)]
    if id not in ids:
        raise ApiError("SLAVE_NOT_FOUND", "从机不存在: %s" % id, 404)
    limit, offset = _limit(ctx, 100, 1000), _offset(ctx)
    since = ctx.query.get("since")
    sql = ("SELECT id, slave_id, temperature, pressure, level, raw, ts "
           "FROM slave_history WHERE slave_id=%s")
    args = [id]
    if since:
        sql += " AND ts >= %s"
        args.append(since)
    sql += " ORDER BY id DESC LIMIT %s OFFSET %s"
    args.extend([limit, offset])
    return {"items": db.query(sql, tuple(args)), "limit": limit, "offset": offset}


@route("GET", "/api/alerts")
def alerts(ctx):
    db = _db_or_503(ctx)
    limit, offset = _limit(ctx, 100, 1000), _offset(ctx)
    where, args = [], []
    sev_raw = ctx.query.get("severity")
    if sev_raw in (None, ""):
        sev_raw = ctx.query.get("level")
    if sev_raw not in (None, ""):
        sev = severity_int(sev_raw, 0)
        if sev not in (1, 2, 3):
            raise ApiError("BAD_REQUEST", "severity 只能是 1/2/3 或 low/medium/high",
                           400, fields=["severity"])
        where.append("severity=%s")
        args.append(sev)
    ack = ctx.query.get("ack")
    if ack in ("0", "false"):
        where.append("acknowledged_at IS NULL")
    elif ack in ("1", "true"):
        where.append("acknowledged_at IS NOT NULL")
    if str(ctx.query.get("include_cleared") or "").lower() not in ("1", "true", "yes"):
        where.append("cleared_at IS NULL")
    if ctx.query.get("since"):
        where.append("ts >= %s")
        args.append(ctx.query["since"])
    sql = ("SELECT id, slave_id, rule_name, level, severity, message, value, ts, "
           "acknowledged_at, acknowledged_by, fingerprint, first_seen, last_seen, "
           "`count`, cleared_at FROM alerts")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT %s OFFSET %s"
    args.extend([limit, offset])
    items = db.query(sql, tuple(args))
    for item in items:
        item["severity_name"] = severity_name(item.get("severity"))
    return {"items": items, "limit": limit, "offset": offset}


@route("POST", "/api/alerts/delete")
def alerts_delete(ctx):
    """按勾选 id 批量删除报警：只删指定记录，返回实际删除数并写审计。"""
    db = _db_or_503(ctx)
    ids = _alert_ids(ctx.body)
    placeholders = ",".join(["%s"] * len(ids))
    deleted = db.execute("DELETE FROM alerts WHERE id IN (%s)" % placeholders, tuple(ids))
    _audit(ctx, "alerts.delete", target="alerts",
           detail={"requested": len(ids), "deleted": deleted})
    return {"requested": len(ids), "deleted": deleted}


# ================= 5.4 配置 =================
@route("GET", "/api/config")
def config_get(ctx):
    cfg = _load_cfg(ctx)
    return {"path": ctx.config_path, "config": mask_secrets(cfg),
            "release": read_image_release()}


@route("GET", "/api/config/schema")
def config_schema(ctx):
    return {"pages": pages()}


@route("GET", "/api/config/backups")
def config_backups(ctx):
    return {"items": S.list_config_backups(),
            "dir": S.backup_dir()}


def _rule_level(value):
    """控制等级规范化为 1/2（兼容旧的 L1/L2/L3 写法）。"""
    if value in (None, ""):
        return 1
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value in (1, 2) else None
    text = str(value).strip().upper()
    if text in ("1", "2"):
        return int(text)
    legacy = {"L1": 1, "L2": 2, "L3": 2}
    return legacy.get(text)


def _validate_rules(rows):
    errors, clean = [], []
    if not isinstance(rows, list):
        return [], [{"field": "rules", "message": "rules 必须是数组"}]
    for i, row in enumerate(rows):
        row = dict(row or {})
        name = (row.get("name") or "").strip()
        kind = row.get("type")
        if not name:
            errors.append({"field": "rules[%d].name" % i, "message": "规则名必填"})
            continue
        item = {"name": name, "type": kind}
        try:
            if kind == "threshold":
                item["register"] = row.get("register") or "temperature"
                if item["register"] not in ("temperature", "pressure"):
                    raise ValueError("register 只能是 temperature/pressure")
                item["op"] = row.get("op") or ">"
                if item["op"] not in (">", ">=", "<", "<=", "=="):
                    raise ValueError("op 非法")
                item["value"] = float(row.get("value"))
            elif kind == "ng_consecutive":
                item["window"] = int(row.get("window") or 3)
                if not 1 <= item["window"] <= 100:
                    raise ValueError("window 需在 1~100")
            else:
                raise ValueError("type 只能是 threshold/ng_consecutive")
        except (TypeError, ValueError) as exc:
            errors.append({"field": "rules[%d]" % i, "message": str(exc)})
            continue
        level = _rule_level(row.get("level"))
        if level is None:
            errors.append({"field": "rules[%d].level" % i,
                           "message": "level 只能是 1/2 或 L1/L2/L3"})
            continue
        raw_sev = row.get("severity")
        if raw_sev in (None, ""):
            sev = 3 if level >= 2 else 2
        else:
            sev = severity_int(raw_sev, 0)
            if sev not in (1, 2, 3):
                errors.append({"field": "rules[%d].severity" % i,
                               "message": "severity 只能是 low/medium/high 或 1/2/3"})
                continue
        item["level"] = level
        item["severity"] = SEVERITY_NAMES[sev]
        clean.append(item)
    return clean, errors


def _validate_slaves(rows, base_regs=None):
    errors, clean = [], []
    if not isinstance(rows, list):
        return [], [{"field": "slaves", "message": "slaves 必须是数组"}]
    try:
        base = MM.normalize_regs(base_regs or {}) if base_regs else {}
    except ValueError as exc:
        return [], [{"field": "modbus.regs", "message": str(exc)}]
    seen = set()
    for i, row in enumerate(rows):
        row = dict(row or {})
        sid = (row.get("id") or "").strip()
        if not re.match(r"^[A-Za-z0-9_\-]{1,32}$", sid):
            errors.append({"field": "slaves[%d].id" % i, "message": "id 需 1~32 位字母数字/_/-"})
            continue
        if sid in seen:
            errors.append({"field": "slaves[%d].id" % i, "message": "id 重复"})
            continue
        seen.add(sid)
        item = {"id": sid, "name": (row.get("name") or sid).strip()[:64],
                "mode": str(row.get("mode") or "tcp").lower(),
                "enabled": bool(row.get("enabled", True))}
        if item["mode"] not in ("tcp", "rtu", "mqtt"):
            errors.append({"field": "slaves[%d].mode" % i, "message": "mode 只能是 tcp/rtu/mqtt"})
            continue
        if item["mode"] == "mqtt":
            # MQTT 从机由 gateway-mqtt-ingest 订阅，不要求 host/串口/unit_id/regs
            clean.append(item)
            continue
        item["unit_id"] = int(row.get("unit_id") or 1)
        if not 0 <= item["unit_id"] <= 247:
            errors.append({"field": "slaves[%d].unit_id" % i, "message": "unit_id 需 0~247"})
            continue
        try:
            if item["mode"] == "tcp":
                item["host"] = (row.get("host") or "127.0.0.1").strip()
                item["port"] = int(row.get("port") or 502)
                if not 1 <= item["port"] <= 65535:
                    raise ValueError("port 需 1~65535")
            else:
                item["device"] = (row.get("device") or "/dev/ttyS3").strip()
                item["baudrate"] = int(row.get("baudrate") or 9600)
        except (TypeError, ValueError) as exc:
            errors.append({"field": "slaves[%d]" % i, "message": str(exc)})
            continue
        raw_regs = dict(base)
        row_regs = row.get("regs")
        if row_regs not in (None, ""):
            if not isinstance(row_regs, dict):
                errors.append({"field": "slaves[%d].regs" % i,
                               "message": "regs 必须是对象"})
                continue
            raw_regs.update(row_regs)
        if not raw_regs:
            raw_regs = {"temperature": 0, "pressure": 1, "control": 10}
        try:
            item["regs"] = MM.normalize_regs(raw_regs)
        except ValueError as exc:
            errors.append({"field": "slaves[%d].regs" % i, "message": str(exc)})
            continue
        clean.append(item)
    if not clean and not errors:
        errors.append({"field": "slaves", "message": "至少一个从机"})
    return clean, errors


def _validate_fleet(cfg, values):
    """校验集群配置；空 token 保留旧值，peer token 按 id 保留。"""
    old = (cfg or {}).get("fleet") or {}
    raw = {}
    if isinstance(values, dict) and isinstance(values.get("fleet"), dict):
        raw = dict(values["fleet"])
    elif isinstance(values, dict):
        raw = dict(values)
    errors = []
    token = str(raw.get("token") or "").strip()
    if not token:
        token = str(old.get("token") or "").strip()
    elif not re.match(r"^[^\s]{32,128}$", token):
        errors.append({"field": "fleet.token", "message": "令牌需 32~128 位且不含空白"})
    enabled = bool(raw.get("enabled", old.get("enabled", False)))
    if enabled and not token:
        errors.append({"field": "fleet.token", "message": "启用集群时必须配置令牌"})
    cluster = str(raw.get("cluster_name") or old.get("cluster_name") or "factory-A").strip()
    if not cluster or len(cluster) > 64:
        errors.append({"field": "fleet.cluster_name", "message": "集群名称需 1~64 位"})
    old_peers = dict((p.get("id"), p) for p in old.get("peers") or []
                     if isinstance(p, dict))
    peers = []
    seen = set()
    rows = raw.get("peers")
    if rows is None:
        rows = old.get("peers") or []
    if not isinstance(rows, list):
        errors.append({"field": "fleet.peers", "message": "peers 必须是数组"})
        rows = []
    if len(rows) > F.MAX_PEERS:
        errors.append({"field": "fleet.peers", "message": "最多 %d 个 peer" % F.MAX_PEERS})
    for i, row in enumerate(rows[:F.MAX_PEERS]):
        raw_token = str((row or {}).get("token") or "").strip()
        if raw_token and not re.match(r"^[^\s]{32,128}$", raw_token):
            errors.append({"field": "fleet.peers[%d].token" % i,
                           "message": "peer 令牌需 32~128 位且不含空白"})
            continue
        try:
            item = F.normalize_peer(row, token)
        except ValueError as exc:
            errors.append({"field": "fleet.peers[%d]" % i, "message": str(exc)})
            continue
        if item["id"] in seen:
            errors.append({"field": "fleet.peers[%d].id" % i, "message": "id 重复"})
            continue
        seen.add(item["id"])
        if not str((row or {}).get("token") or "").strip():
            item["token"] = (old_peers.get(item["id"]) or {}).get("token") or token
        if not re.match(r"^[A-Za-z0-9_\-]{1,32}$", item["id"]):
            errors.append({"field": "fleet.peers[%d].id" % i,
                           "message": "id 需 1~32 位字母数字/_/-"})
            continue
        item["base_url"] = item["base_url"].rstrip("/")
        peers.append(item)
    return {"enabled": enabled, "cluster_name": cluster, "token": token,
            "peers": peers}, errors


def _apply_page_values(cfg, page_id, values):
    if not any(p["id"] == page_id for p in pages()):
        raise ApiError("CONFIG_INVALID", "未知配置页: %s" % page_id, 400,
                       fields=["page"])
    page_def = [p for p in pages() if p["id"] == page_id][0]
    special = page_def.get("special")
    if special == "rules" and isinstance(values, dict) and "rules" in values:
        clean, errors = _validate_rules(values["rules"])
        if errors:
            raise ApiError("CONFIG_INVALID", "规则校验失败", 400, fields=errors)
        cfg["rules"] = clean
        return cfg
    if special == "slaves" and isinstance(values, dict) and "slaves" in values:
        clean, errors = _validate_slaves(
            values["slaves"], (cfg.get("modbus") or {}).get("regs"))
        if errors:
            raise ApiError("CONFIG_INVALID", "从机校验失败", 400, fields=errors)
        cfg.setdefault("modbus", {})["slaves"] = clean
        return cfg
    if special == "fleet":
        clean, errors = _validate_fleet(cfg, values)
        if errors:
            raise ApiError("CONFIG_INVALID", "集群配置校验失败", 400, fields=errors)
        cfg["fleet"] = clean
        return cfg
    clean, errors = validate_values(page_id, values)
    if errors:
        raise ApiError("CONFIG_INVALID", "配置校验失败", 400, fields=errors)
    return merge_values(cfg, page_id, clean)


def _validate_flat(data):
    """把 {扁平路径: 值} 按页面分组校验；用于 data/text 形态的 validate。"""
    clean, errors, page_ids = {}, [], []
    for page in pages():
        paths = [f["path"] for f in page.get("fields") or []]
        present = dict((k, v) for k, v in data.items() if k in paths)
        if not present:
            continue
        c, e = validate_values(page["id"], present)
        clean.update(c)
        errors.extend(e)
        page_ids.append(page["id"])
    return clean, errors, page_ids


def _cfg_diff(old, new, prefix=""):
    """只列出真正变化的叶子路径，给 save 的 dry_run 用。"""
    out = []
    keys = set((old or {}).keys()) | set((new or {}).keys())
    for key in sorted(keys):
        path = "%s.%s" % (prefix, key) if prefix else key
        a = (old or {}).get(key)
        b = (new or {}).get(key)
        if isinstance(a, dict) and isinstance(b, dict):
            out.extend(_cfg_diff(a, b, path))
        elif a != b:
            out.append({"path": path, "old": a, "new": b})
    return out


@route("POST", "/api/config/validate")
def config_validate(ctx):
    body = ctx.body or {}
    page_id = body.get("page")
    if not page_id:
        # 文档约定也允许 {"data": 表单对象} 或 {"text": "<yaml>"} 两种形态
        if isinstance(body.get("text"), str):
            try:
                doc = yaml.safe_load(body["text"])
            except Exception as exc:
                raise ApiError("CONFIG_INVALID", "YAML 解析失败: %s" % exc, 400)
            if not isinstance(doc, dict):
                raise ApiError("CONFIG_INVALID", "配置顶层必须是对象", 400)
            data = {}
            for page in pages():
                for field in page.get("fields") or []:
                    val = get_path(doc, field["path"], None)
                    if val is not None:
                        data[field["path"]] = val
        elif isinstance(body.get("data"), dict):
            data = body["data"]
        else:
            raise ApiError("BAD_REQUEST", "需要 page+values、data 或 text", 400,
                           fields=["page"])
        clean, errors, page_ids = _validate_flat(data)
        return {"valid": not errors, "clean": clean, "errors": errors,
                "restart_units": restart_units(page_ids)}
    values = body.get("values") or {}
    page_def = [p for p in pages() if p["id"] == page_id]
    if not page_def:
        raise ApiError("CONFIG_INVALID", "未知配置页: %s" % page_id, 400, fields=["page"])
    special = page_def[0].get("special")
    if special == "rules" and isinstance(values, dict) and "rules" in values:
        clean, errors = _validate_rules(values["rules"])
        return {"valid": not errors, "clean": {"rules": clean}, "errors": errors,
                "restart_units": restart_units([page_id])}
    if special == "slaves" and isinstance(values, dict) and "slaves" in values:
        base_regs = (getattr(ctx, "cfg", None) or {}).get("modbus", {}).get("regs")
        clean, errors = _validate_slaves(values["slaves"], base_regs)
        return {"valid": not errors, "clean": {"slaves": clean}, "errors": errors,
                "restart_units": restart_units([page_id])}
    if special == "fleet":
        clean, errors = _validate_fleet(getattr(ctx, "cfg", None) or {}, values)
        return {"valid": not errors, "clean": {"fleet": clean}, "errors": errors,
                "restart_units": []}
    clean, errors = validate_values(page_id, values)
    return {"valid": not errors, "clean": clean, "errors": errors,
            "restart_units": restart_units([page_id])}


@route("POST", "/api/config/save")
def config_save(ctx):
    body = ctx.body or {}
    cfg = _load_cfg(ctx)
    page_ids = []
    if body.get("page"):
        cfg = _apply_page_values(cfg, body["page"], body.get("values") or {})
        page_ids = [body["page"]]
    elif isinstance(body.get("data"), dict):
        for page in pages():
            present = dict((k, v) for k, v in body["data"].items()
                           if k in (page.get("fields") and [f["path"] for f in page["fields"]] or []))
            if present:
                cfg = _apply_page_values(cfg, page["id"], present)
                page_ids.append(page["id"])
    elif isinstance(body.get("text"), str):
        try:
            cfg = yaml.safe_load(body["text"])
        except Exception as exc:
            raise ApiError("CONFIG_INVALID", "YAML 解析失败: %s" % exc, 400)
        if not isinstance(cfg, dict):
            raise ApiError("CONFIG_INVALID", "配置顶层必须是对象", 400)
    else:
        raise ApiError("BAD_REQUEST", "需要 page+values、data 或 text", 400)
    if body.get("dry_run"):
        original = _load_cfg(ctx)
        return {"dry_run": True, "changed": _cfg_diff(original, cfg),
                "backup": None, "restart_units": restart_units(page_ids),
                "saved_at": None, "pages": page_ids}
    backup = _backup_config(ctx)
    _write_config(ctx, cfg)
    units = restart_units(page_ids)
    _audit(ctx, "config.save", target=",".join(page_ids) or "raw",
           detail={"backup": backup, "units": units})
    return {"backup": os.path.basename(backup), "restart_units": units,
            "saved_at": _now_iso(), "pages": page_ids}


@route("POST", "/api/config/apply")
def config_apply(ctx):
    body = ctx.body or {}
    units = body.get("units")
    if not units:
        units = [u for u in S.RESTARTABLE if u.startswith("gateway-")]
    results = []
    for unit in units:
        if unit not in S.RESTARTABLE:
            results.append({"unit": unit, "ok": False, "message": "不允许重启"})
            continue
        try:
            results.append(S.restart_unit(unit))
        except Exception as exc:
            results.append({"unit": unit, "ok": False, "message": str(exc)})
    _audit(ctx, "config.apply", target=",".join(units),
           detail={"results": results})
    return {"results": results}


@route("POST", "/api/config/restore")
def config_restore(ctx):
    body = ctx.body or {}
    name = body.get("file") or body.get("backup") or ""
    try:
        path = S.safe_backup_path(name)
    except ValueError as exc:
        raise ApiError("CONFIG_INVALID", str(exc), 400, fields=["file"])
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
    except Exception as exc:
        raise ApiError("CONFIG_INVALID", "备份读取失败: %s" % exc, 400)
    if not isinstance(cfg, dict):
        raise ApiError("CONFIG_INVALID", "备份内容不是对象", 400)
    current = _load_cfg(ctx)
    _backup_config(ctx)
    _write_config(ctx, cfg)
    _audit(ctx, "config.restore", target=name,
           detail={"removed": [k for k in current if k not in cfg]})
    return {"restored": name, "restart_units": ["gateway-control", "gateway-uplink",
                                                "gateway-detect"]}


# ================= 5.5 服务 / 队列 =================
@route("GET", "/api/protocols")
def protocols_get(ctx):
    cfg = ctx.cfg or {}
    prot = cfg.get("protocols") or {}
    slaves = [s for s in (cfg.get("slaves") or []) if s.get("enabled", True)]
    slave_n = len(slaves)
    ms = prot.get("modbus_slave") or {}
    opc = prot.get("opcua") or {}
    mq = prot.get("mqtt_cmd") or {}
    stride = int(ms.get("slave_stride") or 10)
    base = int(ms.get("base_address") or 0)

    def _listening(host, port):
        try:
            with socket.create_connection((("127.0.0.1" if host in ("0.0.0.0", "") else host),
                                           int(port)), timeout=0.3):
                return True
        except Exception:
            return False

    state = read_state(STATE_PATH)
    cmds = [k for k, v in (state.get("control_cmd") or {}).items()
            if isinstance(v, dict) and v.get("level") is not None]
    return {
        "modbus_slave": {
            **ms,
            "unit": "gateway-modbus-slave",
            "status": S.unit_status("gateway-modbus-slave"),
            "listening": _listening(ms.get("host") or "0.0.0.0", ms.get("port") or 15020),
            "registers": {"base": base, "stride": stride,
                          "count": base + max(1, slave_n) * stride,
                          "slaves": slave_n},
        },
        "opcua": {
            **opc,
            "unit": "gateway-opcua",
            "status": S.unit_status("gateway-opcua"),
            "listening": _listening("127.0.0.1", opc.get("port") or 4840),
            "asyncua": (importlib.util.find_spec("asyncua") is not None
                        or S.unit_status("gateway-opcua").get("active") == "active"
                        or _listening("127.0.0.1", opc.get("port") or 4840)),
            "endpoint": "opc.tcp://%s:%s" % (opc.get("host") or "0.0.0.0", opc.get("port") or 4840),
        },
        "mqtt_cmd": {
            **mq,
            "unit": "gateway-mqtt-cmd",
            "status": S.unit_status("gateway-mqtt-cmd"),
            "pending": cmds,
            "topic": "%s/cmd/<slave>" % ((cfg.get("mqtt") or {}).get("topic_prefix") or "gateway"),
        },
    }


@route("GET", "/api/metrics")
def metrics_get(ctx):
    """诊断页/脚本使用的 JSON 指标快照（登录会话即可读）。"""
    return MET.collect(ctx.cfg, db=ctx.db)


@route("GET", "/api/system/backups")
def system_backups(ctx):
    """全量备份列表；只读目录，不触碰运行配置。"""
    return {"ok": True, "keep": MAINT.BUNDLE_KEEP,
            "backups": MAINT.list_bundles()}


@route("POST", "/api/system/backup")
def system_backup(ctx):
    """按需生成全量备份（配置/状态/公开证书/MySQL），同步返回文件摘要。"""
    body = ctx.body or {}
    try:
        result = MAINT.bundle(ctx.cfg, include_db=bool(body.get("include_db", True)))
    except Exception as exc:
        raise ApiError("BACKUP_FAILED", "全量备份失败: %s" % exc, 503)
    _audit(ctx, "system.backup", target=result["file"])
    return result


@route("GET", "/api/diagnostics")
def diagnostics_get(ctx):
    return D.collect(ctx.cfg)


@route("POST", "/api/diagnostics/probe")
def diagnostics_probe(ctx):
    body = ctx.body or {}
    slave_id = (body.get("slave_id") or "").strip()
    if not slave_id:
        raise ApiError("BAD_REQUEST", "需要 slave_id", 400, fields=["slave_id"])
    try:
        result = D.probe_slave(ctx.cfg, slave_id)
    except ValueError as exc:
        raise ApiError("NOT_FOUND", str(exc), 404, fields=["slave_id"])
    _audit(ctx, "diagnostics.probe", target=slave_id,
           detail={"ok": result.get("ok"), "latency_ms": result.get("latency_ms")})
    return result


@route("POST", "/api/diagnostics/check")
def diagnostics_check(ctx):
    body = ctx.body or {}
    result = {"checks": D.checks(ctx.cfg)}
    if body.get("probe_all"):
        result["probes"] = D.probe_all(ctx.cfg)
    _audit(ctx, "diagnostics.check", target="all",
           detail={"probe_all": bool(body.get("probe_all"))})
    return result


@route("POST", "/api/diagnostics/ping")
def diagnostics_ping(ctx):
    body = ctx.body if isinstance(ctx.body, dict) else {}
    target = str(body.get("target") or "").strip()
    if not target:
        raise ApiError("VALIDATION_FAILED", "请输入 IP 或主机名", 400, fields=["target"])
    try:
        result = D.ping_host(target)
    except ValueError as exc:
        raise ApiError("VALIDATION_FAILED", str(exc), 400, fields=["target"])
    _audit(ctx, "diagnostics.ping", target=target, detail={
        "ok": result.get("ok"), "avg_ms": result.get("avg_ms"),
        "packet_loss": result.get("packet_loss")})
    return result


@route("GET", "/api/diagnostics/export")
def diagnostics_export(ctx):
    result = D.export(ctx.cfg)
    _audit(ctx, "diagnostics.export", target=result.get("filename"))
    return result


@route("GET", "/api/fleet/info")
def fleet_info(ctx):
    return {"device_id": (ctx.cfg.get("gateway") or {}).get("device_id"),
            "site": (ctx.cfg.get("gateway") or {}).get("site"),
            "cluster_name": (ctx.cfg.get("fleet") or {}).get("cluster_name"),
            "version": D.VERSION,
            "time": time.strftime("%Y-%m-%dT%H:%M:%S")}


@route("GET", "/api/fleet/status")
def fleet_status(ctx):
    return F.status(F.load_peers(ctx.cfg))


@route("POST", "/api/fleet/action")
def fleet_action(ctx):
    body = ctx.body or {}
    try:
        result = F.action(ctx.cfg, body)
    except F.FleetError as exc:
        raise ApiError("FLEET_INVALID", str(exc), 400)
    _audit(ctx, "fleet.action", target=str(body.get("action") or ""),
           detail={"peers": body.get("peers") or [], "page": body.get("page"),
                   "unit": body.get("unit")})
    return result


@route("GET", "/api/services")
def services_list(ctx):
    db = get_database(ctx.cfg)
    return {"items": S.services_status(), "units": S.UNITS,
            "db": {"ok": bool(db.enabled), "detail": db.unavailable_reason()}}


@route("GET", "/api/services/{unit}/logs")
def services_logs(ctx, unit):
    try:
        lines = S.service_logs(unit, _limit(ctx, 100, 300))
    except ValueError as exc:
        raise ApiError("BAD_REQUEST", str(exc), 400, fields=["unit"])
    return {"unit": unit, "lines": lines}


@route("GET", "/api/queue")
def queue(ctx):
    cfg = _load_cfg(ctx)
    return S.queue_stats((cfg.get("storage") or {}).get("db_path"))


@route("POST", "/api/services/{unit}/restart")
def services_restart(ctx, unit):
    if not S.units_known(unit):
        raise ApiError("BAD_REQUEST", "未知服务: %s" % unit, 400, fields=["unit"])
    try:
        result = S.restart_unit(unit)
    except ValueError as exc:
        raise ApiError("FORBIDDEN", str(exc), 403, fields=["unit"])
    _audit(ctx, "service.restart", target=unit, result="ok" if result["ok"] else "error")
    return result


PROTOCOL_TOGGLE_UNITS = {"gateway-modbus-slave", "gateway-opcua", "gateway-mqtt-cmd"}


def _service_config_key(unit):
    return {"strongswan": ("vpn", "enabled"),
            "gateway-modbus-slave": ("protocols", "modbus_slave", "enabled"),
            "gateway-opcua": ("protocols", "opcua", "enabled"),
            "gateway-mqtt-cmd": ("protocols", "mqtt_cmd", "enabled")}.get(unit)


def _sync_service_config(ctx, unit, enabled):
    """开关成功后把意图写回 config.yaml（IPsec/检测/协议状态与配置一致）。"""
    target = _service_config_key(unit)
    if not target:
        return False, ""
    path = ".".join(target)
    try:
        cfg = _load_cfg(ctx)
        current = get_path(cfg, path)
        if current is not None and bool(current) == bool(enabled):
            return True, ""
        set_path(cfg, path, bool(enabled))
        _backup_config(ctx)
        _write_config(ctx, cfg)
        ctx.cfg = cfg
        return True, ""
    except Exception as exc:
        return False, "配置写回失败: %s" % exc


def _service_unit_active(unit):
    try:
        return (S.unit_status(unit) or {}).get("active") == "active"
    except Exception:
        return False


def _wait_protocol_active(unit, timeout=1.2, settle=0.5):
    """协议服务启动后先等它进入 active，再稍等确认没有立即退出。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _service_unit_active(unit):
            break
        time.sleep(0.15)
    else:
        return False
    time.sleep(settle)
    return _service_unit_active(unit)


def _service_toggle_impl(ctx, unit, enabled):
    if not S.units_known(unit):
        raise ApiError("SERVICE_UNKNOWN", "未知服务: %s" % unit, 400, fields=["unit"])
    if unit not in S.TOGGLEABLE:
        raise ApiError("SERVICE_NOT_TOGGLEABLE", "该服务不允许 Web 开关: %s" % unit,
                       400, fields=["unit"])
    protocol = unit in PROTOCOL_TOGGLE_UNITS
    previous_enabled = None
    rolled_back = False
    synced = False
    warning = ""
    if protocol:
        target = _service_config_key(unit)
        previous_enabled = bool(get_path(_load_cfg(ctx), ".".join(target))) if target else False
        if enabled:
            # 协议服务发现 enabled=false 会立刻退出，必须先写配置再启动。
            synced, warning = _sync_service_config(ctx, unit, True)
            if not synced:
                _audit(ctx, "service.start", target=unit, result="error",
                       detail={"config_synced": False, "active": None,
                               "config_rolled_back": False})
                raise ApiError("SERVICE_CONFIG_FAILED", warning or "配置写回失败", 500,
                               fields=["config"])
    try:
        result = S.start_unit(unit) if enabled else S.stop_unit(unit)
    except Exception as exc:
        if protocol and enabled and previous_enabled is False:
            try:
                S.stop_unit(unit)
            except Exception:
                pass
            _sync_service_config(ctx, unit, False)
        _audit(ctx, "service.start" if enabled else "service.stop", target=unit,
               result="error", detail={"error": str(exc), "config_synced": False})
        if isinstance(exc, ValueError):
            raise ApiError("SERVICE_NOT_TOGGLEABLE", str(exc), 400, fields=["unit"])
        raise
    if protocol and enabled:
        if result.get("ok") and not _wait_protocol_active(unit):
            result["ok"] = False
            result["message"] = "服务启动后未保持运行: %s" % (result.get("message") or "active=inactive")
        if not result.get("ok"):
            # 启动失败时把服务停干净，并恢复配置原值，避免开关/配置假成功。
            try:
                S.stop_unit(unit)
            except Exception:
                pass
            if previous_enabled is False:
                ok_rb, rb_warning = _sync_service_config(ctx, unit, False)
                rolled_back = ok_rb
                if rb_warning:
                    warning = (warning + "; " if warning else "") + rb_warning
    if not protocol and result.get("ok"):
        if _service_config_key(unit):
            synced, warning = _sync_service_config(ctx, unit, enabled)
        else:
            # 例如 gateway-detect：服务进程启停不再改持久开关（开关由检测页/配置页控制）。
            synced = True
    elif protocol and not enabled and result.get("ok"):
        synced, warning = _sync_service_config(ctx, unit, False)
    result["config_synced"] = bool(synced) and not rolled_back
    if rolled_back:
        result["config_rolled_back"] = True
    if warning:
        result["warning"] = warning
    _audit(ctx, "service.start" if enabled else "service.stop", target=unit,
           result="ok" if result.get("ok") else "error",
           detail={"config_synced": result.get("config_synced"),
                   "active": result.get("active"),
                   "config_rolled_back": rolled_back})
    if not result.get("ok"):
        raise ApiError("SERVICE_ACTION_FAILED",
                       result.get("message") or "服务操作失败", 502,
                       fields=["unit"], extra={"result": result})
    return result


_service_toggle_lock = threading.Lock()


def _service_toggle(ctx, unit, enabled):
    # 串行化“写配置 + systemctl + 回滚”，避免并发开关互相覆盖配置。
    with _service_toggle_lock:
        return _service_toggle_impl(ctx, unit, enabled)


@route("POST", "/api/services/{unit}/start")
def services_start(ctx, unit):
    return _service_toggle(ctx, unit, True)


@route("POST", "/api/services/{unit}/stop")
def services_stop(ctx, unit):
    return _service_toggle(ctx, unit, False)


# ================= 5.6 系统 =================
@route("GET", "/api/system")
def system(ctx):
    info = S.system_info()
    info["timezone"] = time.strftime("%Z")
    info["db"] = {"enabled": get_database(ctx.cfg).enabled}
    info["hmi_pin"] = PIN.status()
    return info


@route("GET", "/api/system/db")
def system_db(ctx):
    db = _db_or_503(ctx)
    ok, detail = db.healthy(deep=True)
    cfg = ctx.cfg
    data = {"ok": bool(ok), "detail": detail, "counts": {}, "retention": {},
            "spool": S.spool_stats(), "backups": S.list_config_backups()}
    try:
        data["counts"] = db.table_counts()
    except Exception as exc:
        data["detail"] = "%s; table_counts: %s" % (detail, exc)
    d = (cfg or {}).get("database") or {}
    for key in ("history_retention_days", "alerts_retention_days",
                "api_calls_retention_days", "audit_retention_days"):
        data["retention"][key] = d.get(key)
    data["spool"]["limit_bytes"] = d.get("spool_limit_bytes", 200 * 1024 * 1024)
    return data


@route("POST", "/api/system/db/backup")
def system_db_backup(ctx):
    _db_or_503(ctx)
    try:
        result = S.db_backup(ctx.cfg)
    except Exception as exc:
        raise ApiError("DB_UNAVAILABLE", "备份失败: %s" % exc, 503)
    _audit(ctx, "system.db.backup", target=result["file"])
    return result


@route("POST", "/api/system/hostname")
def system_hostname(ctx):
    body = ctx.body or {}
    try:
        result = S.set_hostname(body.get("hostname"))
    except ValueError as exc:
        raise ApiError("CONFIG_INVALID", str(exc), 400, fields=["hostname"])
    except RuntimeError as exc:
        raise ApiError("SYSTEM_ERROR", str(exc), 500)
    _audit(ctx, "system.hostname", target=result["hostname"])
    return result


@route("POST", "/api/system/timezone")
def system_timezone(ctx):
    body = ctx.body or {}
    try:
        result = S.set_timezone(body.get("timezone"))
    except ValueError as exc:
        raise ApiError("CONFIG_INVALID", str(exc), 400, fields=["timezone"])
    except RuntimeError as exc:
        raise ApiError("SYSTEM_ERROR", str(exc), 500)
    _audit(ctx, "system.timezone", target=result["timezone"])
    return result


@route("POST", "/api/system/ntp")
def system_ntp(ctx):
    body = ctx.body or {}
    try:
        result = S.set_ntp(bool(body.get("enabled")), body.get("servers") or [])
    except ValueError as exc:
        raise ApiError("CONFIG_INVALID", str(exc), 400, fields=["servers"])
    except RuntimeError as exc:
        raise ApiError("SYSTEM_ERROR", str(exc), 500)
    _audit(ctx, "system.ntp", detail=result)
    return result


@route("POST", "/api/system/reboot")
def system_reboot(ctx):
    result = S.request_reboot()
    _audit(ctx, "system.reboot")
    return result


@route("PUT", "/api/system/hmi-pin")
def system_hmi_pin(ctx):
    """板端 PIN 管理：action=set 设置/改 PIN；clear 清除；options 只改锁屏开关。"""
    body = ctx.body or {}
    action = (body.get("action") or "").strip()
    if action not in ("set", "clear", "options"):
        raise ApiError("BAD_REQUEST", "action 须为 set / clear / options", 400,
                       fields=["action"])
    try:
        if action == "set":
            st = PIN.set_pin(body.get("pin"), current=body.get("current"),
                             view_required=body.get("view_required"),
                             autolock_minutes=body.get("autolock_minutes"))
        elif action == "clear":
            st = PIN.clear_pin(body.get("current"))
        else:
            st = PIN.set_options(view_required=body.get("view_required"),
                                 autolock_minutes=body.get("autolock_minutes"))
    except PIN.PinError as exc:
        _audit(ctx, "hmi.pin.%s" % action, result="error",
               detail={"code": exc.code})
        raise _pin_error(exc)
    _audit(ctx, "hmi.pin.%s" % action)
    return st


# ================= 5.7 网络 / 5.8 VPN =================
@route("GET", "/api/network")
def network(ctx):
    cfg = _load_cfg(ctx)
    data = S.network_status()
    data["policy"] = NET.status(cfg)
    return data


@route("POST", "/api/network/apply")
def network_apply_endpoint(ctx):
    """预览/应用管理面隔离规则；应用成功后 120 秒内必须 confirm。"""
    cfg = _load_cfg(ctx)
    body = ctx.body or {}
    dry_run = bool(body.get("dry_run"))
    try:
        result = NET.apply(cfg, dry_run=dry_run)
    except NET.NetworkError as exc:
        raise ApiError("NETWORK_APPLY_INVALID", exc.message, 400,
                       fields=[exc.field] if exc.field else [])
    except Exception as exc:
        raise ApiError("NETWORK_APPLY_FAILED", "网络策略应用失败: %s" % exc, 502)
    _audit(ctx, "network.apply", target="firewall", detail={"dry_run": dry_run})
    return result


@route("POST", "/api/network/confirm")
def network_confirm_endpoint(ctx):
    """确认新策略，取消自动回滚定时器。"""
    body = ctx.body or {}
    try:
        result = NET.confirm(body.get("token") or "")
    except NET.NetworkError as exc:
        code = "NETWORK_CONFIRM_INVALID" if "没有待确认" in exc.message else "NETWORK_CONFIRM_FAILED"
        raise ApiError(code, exc.message, 409)
    _audit(ctx, "network.confirm", target="firewall")
    return result


@route("POST", "/api/network/rollback")
def network_rollback_endpoint(ctx):
    """立即恢复上一份规则（管理员可在锁定前自救）。"""
    body = ctx.body or {}
    try:
        result = NET.rollback(body.get("token") or "")
    except NET.NetworkError as exc:
        raise ApiError("NETWORK_ROLLBACK_FAILED", exc.message, 409)
    _audit(ctx, "network.rollback", target="firewall")
    return result


@route("GET", "/api/security")
def security(ctx):
    cfg = _load_cfg(ctx)
    return {"config": mask_secrets({"security": cfg.get("security") or {},
                                    "mqtt": cfg.get("mqtt") or {}}),
            "status": SEC.status(cfg)}


@route("POST", "/api/security/apply")
def security_apply_endpoint(ctx):
    """生成 Web 自签证书 / 写 MQTT TLS 与 ACL；dry_run 只预览。"""
    cfg = _load_cfg(ctx)
    dry_run = bool((ctx.body or {}).get("dry_run"))
    try:
        result = SEC.apply(cfg, dry_run=dry_run)
    except SEC.SecurityError as exc:
        raise ApiError("SECURITY_APPLY_INVALID", exc.message, 400,
                       fields=[exc.field] if exc.field else [])
    except Exception as exc:
        raise ApiError("SECURITY_APPLY_FAILED", "安全配置应用失败: %s" % exc, 502)
    _audit(ctx, "security.apply", target="web+mqtt", detail={"dry_run": dry_run})
    if not result.get("ok") and not dry_run:
        raise ApiError("SECURITY_APPLY_FAILED", "安全配置应用失败，请查看输出", 502,
                       extra={"result": result})
    return result


@route("POST", "/api/security/cert")
def security_cert_endpoint(ctx):
    """生成或上传 Web TLS 证书；私钥不返回。"""
    cfg = _load_cfg(ctx)
    body = ctx.body or {}
    action = (body.get("action") or "").strip()
    web = (cfg.get("security") or {}).get("web") or {}
    cert = web.get("cert") or SEC.DEFAULT_CERT
    key = web.get("key") or SEC.DEFAULT_KEY
    try:
        if action == "generate":
            result = SEC.ensure_self_signed(cert, key, force=bool(body.get("force")))
            _audit(ctx, "security.cert.generate", target="web")
            return {"ok": True, "cert": SEC.cert_status(cert), "created": result.get("created")}
        if action == "upload":
            SEC.upload_cert(cert, key, body.get("cert_pem") or "", body.get("key_pem") or "")
            _audit(ctx, "security.cert.upload", target="web")
            return {"ok": True, "cert": SEC.cert_status(cert)}
        raise ApiError("CONFIG_INVALID", "action 必须是 generate 或 upload", 400)
    except SEC.SecurityError as exc:
        raise ApiError("SECURITY_CERT_INVALID", exc.message, 400,
                       fields=[exc.field] if exc.field else [])


@route("GET", "/api/ota")
def ota_status(ctx):
    cfg = _load_cfg(ctx)
    return OTA.status(cfg=cfg)


@route("POST", "/api/ota/upload")
def ota_upload(ctx):
    """上传签名 tar.gz（base64）；写入后延迟重启，健康检查失败自动回滚。"""
    cfg = _load_cfg(ctx)
    body = ctx.body or {}
    raw = body.get("data_b64") or body.get("data")
    if not raw:
        raise ApiError("CONFIG_INVALID", "缺少升级包 data_b64", 400,
                       fields=["data_b64"])
    try:
        data = base64.b64decode(str(raw).encode("ascii"), validate=True)
    except Exception:
        raise ApiError("CONFIG_INVALID", "升级包不是合法 base64", 400,
                       fields=["data_b64"])
    try:
        result = OTA.install(data, cfg=cfg,
                             restart=bool(body.get("restart", True)),
                             allow_downgrade=body.get("allow_downgrade"))
    except OTA.OtaError as exc:
        raise ApiError("OTA_INVALID", exc.message, 400,
                       fields=[exc.field] if exc.field else [])
    except Exception as exc:
        raise ApiError("OTA_FAILED", "升级包处理失败: %s" % exc, 502)
    _audit(ctx, "ota.upload", target=result.get("version"),
           detail={"version": result.get("version"), "files": result.get("files"),
                   "status": result.get("status")})
    return result


@route("POST", "/api/ota/rollback")
def ota_rollback(ctx):
    body = ctx.body or {}
    try:
        result = OTA.rollback(body.get("backup") or "")
    except OTA.OtaError as exc:
        raise ApiError("OTA_ROLLBACK_FAILED", exc.message, 409)
    except Exception as exc:
        raise ApiError("OTA_ROLLBACK_FAILED", "回滚失败: %s" % exc, 502)
    _audit(ctx, "ota.rollback", target=result.get("version"))
    return result


@route("GET", "/api/vpn")
def vpn(ctx):
    cfg = _load_cfg(ctx)
    vpn_cfg = mask_secrets({"vpn": cfg.get("vpn") or {}}).get("vpn") or {}
    vpn_cfg.setdefault("mode", "initiator")
    try:
        certs = VPN_CERTS.status()
    except VPN_CERTS.VpnCertError as exc:
        certs = {"error": exc.message}
    return {"status": S.vpn_status(cfg), "config": vpn_cfg,
            "auth_mode": vpn_cfg.get("auth"),
            "applied": VPN_SWITCH.read_applied(),
            "certs": certs,
            "service": S.unit_status("strongswan")}


@route("POST", "/api/vpn/apply")
def vpn_apply_endpoint(ctx):
    """按当前 config.yaml 重建配置；支持 EAP-AKA/PSK/证书，失败自动回滚。"""
    cfg = _load_cfg(ctx)
    dry_run = bool((ctx.body or {}).get("dry_run"))
    vpn_cfg = cfg.get("vpn") or {}
    try:
        result = VPN_SWITCH.switch(cfg, dry_run=dry_run)
    except VPN.VpnApplyError as exc:
        raise ApiError("VPN_APPLY_INVALID", exc.message, 400,
                       fields=[exc.field] if exc.field else [],
                       extra={"result": getattr(exc, "result", None)})
    except Exception as exc:
        raise ApiError("VPN_APPLY_FAILED", "隧道重建失败: %s" % exc, 502)
    _audit(ctx, "vpn.apply", target="%s/%s" % (vpn_cfg.get("auth"), vpn_cfg.get("mode")),
           detail={"ok": result.get("ok"), "dry_run": dry_run,
                   "rolled_back": result.get("rolled_back"),
                   "exit_code": result.get("exit_code")})
    if not result.get("ok"):
        raise ApiError("VPN_APPLY_FAILED", "隧道重建失败，请查看输出", 502,
                       extra={"result": result})
    return result


@route("POST", "/api/vpn/certs")
def vpn_certs_endpoint(ctx):
    """上传或板端生成证书；私钥不返回。"""
    body = ctx.body or {}
    action = (body.get("action") or "").strip()
    try:
        if action == "upload":
            kind = (body.get("kind") or "").strip()
            result = VPN_CERTS.save_pem(kind, body.get("pem") or "")
            _audit(ctx, "vpn.cert.upload", target=kind)
            return {"ok": True, "certs": result}
        if action == "generate":
            local_id = (body.get("local_id") or
                        ((_load_cfg(ctx).get("vpn") or {}).get("local_id")))
            result = VPN_CERTS.generate(force=bool(body.get("force")), local_id=local_id)
            _audit(ctx, "vpn.cert.generate", target="cert",
                   result="ok" if result.get("ok") else "error")
            if not result.get("ok"):
                raise ApiError("VPN_CERT_FAILED", "证书生成失败", 502,
                               extra={"result": result})
            return result
        raise ApiError("CONFIG_INVALID", "action 必须是 upload 或 generate", 400)
    except VPN_CERTS.VpnCertError as exc:
        raise ApiError("VPN_CERT_INVALID", exc.message, 400,
                       fields=[exc.field] if exc.field else [])


@route("GET", "/api/vpn/catalog")
def vpn_catalog(ctx):
    marker = "/etc/gateway/ipsec-profile"
    current = None
    try:
        with open(marker, "r", encoding="utf-8") as f:
            current = f.read().strip() or None
    except OSError:
        current = None
    return {"profiles": VPN_PROFILES, "current": current or "compat"}


VPN_PROFILES = {
    "compat": {"name": "兼容", "desc": "保留 MODP-1024/SHA1/3DES，兼容 Windows/老设备",
               "ike": ["aes256-sha256-modp1024", "aes256-sha1-modp1024",
                       "aes256-sha256-ecp256", "aes256-sha256-modp2048"],
               "esp": ["aes256-sha256", "aes256-sha1", "aes128-sha256", "3des-sha1"]},
    "strong": {"name": "强", "desc": "只保留现代套件（ECP/GCM/SHA256+）",
               "ike": ["aes256-sha256-ecp384", "aes256-sha256-ecp256",
                       "aes256gcm16-prfsha256-ecp256"],
               "esp": ["aes256gcm16-ecp384", "aes256gcm16-ecp256",
                       "aes256-sha256-ecp256"]},
    "legacy": {"name": "老旧", "desc": "只留 1024 位老设备可用套件",
               "ike": ["aes128-sha1-modp1024", "aes256-sha1-modp1024",
                       "3des-sha1-modp1024"],
               "esp": ["aes128-sha1", "aes256-sha1", "3des-sha1"]},
}


@route("POST", "/api/vpn/profile")
def vpn_profile(ctx):
    body = ctx.body or {}
    name = body.get("profile") or body.get("name")
    if name not in VPN_PROFILES:
        raise ApiError("CONFIG_INVALID", "未知加密档位: %s" % name, 400,
                       fields=["profile"])
    marker = "/etc/gateway/ipsec-profile"
    script = "/opt/gateway/ipsec/ipsec-profile.sh"
    applied = False
    hint = ""
    try:
        if os.path.exists(script):
            env = dict(os.environ, PROFILE=name, GATEWAY_PROFILE=name)
            proc = subprocess.run(["/bin/bash", script], env=env, timeout=20,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.decode("utf-8", "replace")[:300])
            applied = True
        else:
            os.makedirs(os.path.dirname(marker), exist_ok=True)
            with open(marker, "w", encoding="utf-8") as f:
                f.write(name + "\n")
            hint = "已写入档位标记；板上缺 ipsec-profile.sh，strongSwan 配置需下次 install-ipsec.sh 重生成"
    except Exception as exc:
        raise ApiError("SYSTEM_ERROR", "应用档位失败: %s" % exc, 500)
    _audit(ctx, "vpn.profile", target=name, detail={"applied": applied, "hint": hint})
    return {"profile": name, "applied": applied, "hint": hint,
            "restart_units": ["gateway-web"] if applied else []}


@route("POST", "/api/vpn/terminate")
def vpn_terminate(ctx):
    body = ctx.body or {}
    ike = (body.get("ike") or "").strip()
    if not re.match(r"^[A-Za-z0-9_.@\-]+(#\d+)?$", ike):
        raise ApiError("CONFIG_INVALID", "IKE SA 名称非法", 400, fields=["ike"])
    if not shutil.which("swanctl"):
        raise ApiError("SYSTEM_ERROR", "板上缺 swanctl", 500)
    proc = subprocess.run(["swanctl", "--terminate", "--ike", ike],
                          timeout=20, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out = (proc.stdout or proc.stderr).decode("utf-8", "replace").strip()
    _audit(ctx, "vpn.terminate", target=ike,
           result="ok" if proc.returncode == 0 else "error", detail={"out": out[:500]})
    if proc.returncode != 0:
        raise ApiError("SYSTEM_ERROR", "断开失败: %s" % (out[:300] or "swanctl rc!=0"), 500)
    return {"terminated": ike, "message": out[:500]}


# ================= 5.9 AI 检测 / 用户 / 审计 =================
@route("GET", "/api/detect")
def detect(ctx):
    data = S.detect_status(ctx.cfg)
    data["service"] = S.unit_status("gateway-detect")
    return data


@route("GET", "/api/detect/frame")
def detect_frame(ctx):
    """实时相机最新帧；文件过期即视为无画面，避免浏览器把旧帧当实时。"""
    d = (ctx.cfg or {}).get("detect") or {}
    if str(d.get("source") or "image").lower() == "camera":
        value = d.get("camera_enabled", True)
        if isinstance(value, str):
            camera_enabled = value.strip().lower() not in ("", "0", "false", "no", "off")
        else:
            camera_enabled = bool(value)
        if not camera_enabled:
            raise ApiError("NOT_FOUND", "相机已关闭", 404)
    path = camera_frame_path()
    if not os.path.isfile(path):
        raise ApiError("NOT_FOUND", "相机画面未就绪", 404)
    if not frame_fresh(path, max_age=10.0):
        raise ApiError("NOT_FOUND", "相机画面已过期，请检查 gateway-detect", 404)
    return FilePayload(path, "image/jpeg")


@route("GET", "/api/detect/images/{name}")
def detect_image(ctx, name):
    if not re.match(r"^[A-Za-z0-9_.\-]+\.(png|jpg|jpeg)$", name):
        raise ApiError("BAD_REQUEST", "图片名非法", 400)
    out_dir = ((ctx.cfg or {}).get("detect") or {}).get("output_dir") or ""
    path = os.path.realpath(os.path.join(out_dir, name))
    if not out_dir or os.path.commonpath([path, os.path.realpath(out_dir)]) != os.path.realpath(out_dir):
        raise ApiError("FORBIDDEN", "图片路径越界", 403)
    if not os.path.isfile(path):
        raise ApiError("NOT_FOUND", "图片不存在", 404)
    ctype = S.IMAGE_TYPES.get(os.path.splitext(name)[1].lower(), "application/octet-stream")
    return FilePayload(path, ctype)


@route("GET", "/api/users")
def users_list(ctx):
    db = _db_or_503(ctx)
    return {"items": A.list_users(db)}


@route("POST", "/api/users")
def users_create(ctx):
    db = _db_or_503(ctx)
    body = ctx.body or {}
    try:
        user = A.create_user(db, (body.get("username") or "").strip(),
                             body.get("password") or "",
                             role=body.get("role") or "viewer",
                             display_name=body.get("display_name"),
                             must_change=bool(body.get("must_change", True)))
    except A.AuthError as exc:
        raise ApiError(exc.code, exc.message, exc.status)
    _audit(ctx, "user.create", target=user["username"], detail={"role": user["role"]})
    return {"user": _user_row(user)}


@route("PUT", "/api/users/{name}")
def users_update(ctx, name):
    db = _db_or_503(ctx)
    body = ctx.body or {}
    try:
        user = A.update_user(db, name, role=body.get("role"),
                             display_name=body.get("display_name"),
                             disabled=body.get("disabled"))
    except A.AuthError as exc:
        raise ApiError(exc.code, exc.message, exc.status)
    _audit(ctx, "user.update", target=name, detail=body)
    return {"user": _user_row(user)}


@route("DELETE", "/api/users/{name}")
def users_delete(ctx, name):
    db = _db_or_503(ctx)
    if ctx.username == name:
        raise ApiError("FORBIDDEN", "不能删除当前登录账号", 403)
    try:
        A.delete_user(db, name)
    except A.AuthError as exc:
        raise ApiError(exc.code, exc.message, exc.status)
    _audit(ctx, "user.delete", target=name)
    return {"deleted": name}


@route("POST", "/api/users/{name}/reset-password")
def users_reset(ctx, name):
    db = _db_or_503(ctx)
    body = ctx.body or {}
    try:
        A.reset_password(db, name, body.get("new_password") or "",
                         must_change=bool(body.get("must_change", True)))
    except A.AuthError as exc:
        raise ApiError(exc.code, exc.message, exc.status)
    _audit(ctx, "user.reset_password", target=name)
    return {"reset": name}


@route("GET", "/api/audit/verify")
def audit_verify(ctx):
    db = _db_or_503(ctx)
    return AC.verify_db(db)


@route("GET", "/api/audit")
def audit_list(ctx):
    db = _db_or_503(ctx)
    kind = ctx.query.get("type") or "actions"
    limit, offset = _limit(ctx, 100, 500), _offset(ctx)
    if kind == "calls":
        rows = db.query(
            "SELECT id, method, path, api_name, user_id, ip, status, duration_ms, "
            "error_code, ts FROM api_calls ORDER BY id DESC LIMIT %s OFFSET %s",
            (limit, offset))
        return {"type": "calls", "items": rows, "limit": limit, "offset": offset}
    rows = db.query(
        "SELECT id, request_id, username, ip, action, target, result, detail, ts "
        "FROM audit_logs ORDER BY id DESC LIMIT %s OFFSET %s", (limit, offset))
    return {"type": "actions", "items": rows, "limit": limit, "offset": offset}


# ================= 5.10 元数据 =================
@route("GET", "/api/meta/apis")
def meta_apis(ctx):
    db = _db_or_503(ctx)
    rows = db.query("SELECT name, method, path, permission, description, updated_at "
                    "FROM api_catalog ORDER BY id")
    if len(rows) < len(API_ROUTES):
        try:
            sync_catalog(db, ctx.log)
            rows = db.query("SELECT name, method, path, permission, description, updated_at "
                            "FROM api_catalog ORDER BY id")
        except Exception:
            pass
    return {"items": rows or catalog_rows(), "total": len(rows or API_ROUTES)}


def dispatch_table():
    return ROUTES
