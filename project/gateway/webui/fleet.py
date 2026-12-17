#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多网关批量运维：主网关纳管 peer。

拓扑是“一个网关当控制台”，不引入中心数据库：
- peers 存主网关 config.yaml；
- peer 侧用共享 X-Fleet-Token 放行白名单 API；
- 批量动作并发 4、单 peer 5s，失败隔离；
- 配置下发只允许 slaves/polling/rules 三页，先 validate 再 save/apply。
"""
import concurrent.futures
import hmac
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:  # 作为包导入
    from . import diagnostics as D
    from . import services as S
    from .config_schema import get_path, pages
except ImportError:  # 作为脚本运行
    import diagnostics as D
    import services as S
    from config_schema import get_path, pages

MAX_PEERS = 32
MAX_RESPONSE = 1024 * 1024
TIMEOUT = 5.0
PAGE_WHITELIST = ("slaves", "polling", "rules")
FLEET_ALLOW = {
    ("GET", "/api/fleet/info"),
    ("GET", "/api/config"), ("GET", "/api/overview"),
    ("GET", "/api/diagnostics"), ("GET", "/api/queue"),
    ("GET", "/api/services"),
    ("POST", "/api/config/validate"), ("POST", "/api/config/save"),
    ("POST", "/api/config/apply"), ("POST", "/api/config/restore"),
    ("POST", "/api/services/{unit}/restart"),
}
_ALLOW_PATTERNS = (
    ("POST", r"^/api/services/[A-Za-z0-9_.@-]+/restart$"),
)
_status_cache = {"ts": 0.0, "key": None, "data": None}
_status_lock = threading.Lock()


class FleetError(ValueError):
    pass


def _bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value in (0, 1, "0", "1", "true", "false", "True", "False"):
        return str(value).lower() in ("1", "true")
    return default


def normalize_peer(raw, fallback_token=""):
    item = dict(raw or {})
    sid = str(item.get("id") or "").strip()
    if not sid:
        raise ValueError("peer.id 不能为空")
    if not (1 <= len(sid) <= 32):
        raise ValueError("peer.id 需 1~32 位")
    url = str(item.get("base_url") or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("peer.base_url 需 http(s)://host[:port]")
    token = str(item.get("token") or "").strip() or fallback_token
    return {
        "id": sid,
        "name": str(item.get("name") or sid).strip()[:64],
        "base_url": url,
        "enabled": _bool(item.get("enabled"), True),
        "verify_tls": _bool(item.get("verify_tls"), True),
        "token": token,
    }


def load_peers(cfg):
    fleet = (cfg or {}).get("fleet") or {}
    token = str(fleet.get("token") or "").strip()
    out = []
    for raw in fleet.get("peers") or []:
        try:
            out.append(normalize_peer(raw, token))
        except ValueError:
            continue
    return out


def mask_peers(cfg):
    out = json.loads(json.dumps(cfg or {}, ensure_ascii=False))
    fleet = out.get("fleet") if isinstance(out.get("fleet"), dict) else None
    if not fleet:
        return out
    fleet["token"] = ""
    for peer in fleet.get("peers") or []:
        if isinstance(peer, dict):
            peer["token"] = ""
    return out


def _allowed(method, path):
    if (method, path) in FLEET_ALLOW:
        return True
    for m, pattern in _ALLOW_PATTERNS:
        if m == method and re.match(pattern, path):
            return True
    return False


def authenticate(cfg, headers, method, path):
    """ peer 侧校验 header；返回 bool，不抛异常。"""
    fleet = (cfg or {}).get("fleet") or {}
    if not _bool(fleet.get("enabled"), False):
        return False
    expected = str(fleet.get("token") or "").strip()
    if len(expected) < 16:
        return False
    got = str((headers or {}).get("X-Fleet-Token") or "").strip()
    if not got or not _allowed(method, path):
        return False
    return hmac.compare_digest(got, expected)


def _opener(peer, timeout):
    if peer["base_url"].startswith("https") and not peer.get("verify_tls", True):
        ctx = ssl._create_unverified_context()
        return urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ctx)), timeout
    return urllib.request.build_opener(), timeout


def request(peer, method, path, body=None, timeout=TIMEOUT):
    started = time.time()
    url = peer["base_url"] + path
    data = None
    headers = {"Accept": "application/json", "X-Fleet-Token": peer.get("token") or ""}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener, timeout = _opener(peer, timeout)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                return {"ok": False, "error": "响应超过 1MB", "latency_ms": _ms(started)}
            text = raw.decode("utf-8", "replace")
            try:
                payload = json.loads(text) if text else {}
            except ValueError:
                return {"ok": False, "error": "响应不是 JSON: %s" % text[:120],
                        "latency_ms": _ms(started)}
            if not payload.get("ok"):
                err = payload.get("error") or {}
                return {"ok": False, "error": err.get("message") or "peer 返回失败",
                        "code": err.get("code"), "latency_ms": _ms(started)}
            return {"ok": True, "data": payload.get("data"), "latency_ms": _ms(started)}
    except urllib.error.HTTPError as exc:
        text = ""
        try:
            text = exc.read(4096).decode("utf-8", "replace")
        except Exception:
            pass
        return {"ok": False, "error": "HTTP %s: %s" % (exc.code, text[:200]),
                "status": exc.code, "latency_ms": _ms(started)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:300], "latency_ms": _ms(started)}


def _ms(started):
    return int((time.time() - started) * 1000)


def _peer_map(peers, ids=None):
    wanted = set(ids or [])
    out = []
    for peer in peers:
        if wanted and peer["id"] not in wanted:
            continue
        if not peer.get("enabled"):
            continue
        out.append(peer)
    return out


def _run_parallel(peers, fn):
    if not peers:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(peers))) as pool:
        futures = {pool.submit(fn, p): p for p in peers}
        out = []
        for fut in concurrent.futures.as_completed(futures):
            peer = futures[fut]
            try:
                row = fut.result()
            except Exception as exc:
                row = {"id": peer["id"], "name": peer.get("name"),
                       "base_url": peer.get("base_url"), "ok": False,
                       "error": str(exc)[:200]}
            row.setdefault("id", peer["id"])
            row.setdefault("name", peer.get("name"))
            row.setdefault("base_url", peer.get("base_url"))
            out.append(row)
    order = {p["id"]: i for i, p in enumerate(peers)}
    out.sort(key=lambda r: order.get(r.get("id"), 999))
    return out


def _status_one(peer):
    r = request(peer, "GET", "/api/fleet/info", timeout=3)
    if not r["ok"]:
        return {"ok": False, "online": False, "error": r.get("error"),
                "latency_ms": r.get("latency_ms")}
    info = r.get("data") or {}
    return {"ok": True, "online": True, "latency_ms": r.get("latency_ms"),
            "device_id": info.get("device_id"), "site": info.get("site"),
            "version": info.get("version"), "cluster_name": info.get("cluster_name"),
            "time": info.get("time")}


def status(peers, use_cache=True):
    key = tuple((p["id"], p["base_url"], p["enabled"]) for p in peers)
    now = time.time()
    if use_cache:
        with _status_lock:
            if _status_cache["key"] == key and now - _status_cache["ts"] < 5:
                return _status_cache["data"]
    rows = _run_parallel(_peer_map(peers), _status_one)
    data = {"peers": rows, "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "online": len([r for r in rows if r.get("online")]),
            "total": len(rows)}
    with _status_lock:
        _status_cache.update({"ts": now, "key": key, "data": data})
    return data


def probe(peers, ids=None):
    return {"peers": _run_parallel(_peer_map(peers, ids), _status_one),
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S")}


def diagnostics(peers, ids=None):
    def one(peer):
        r = request(peer, "GET", "/api/diagnostics", timeout=8)
        if not r["ok"]:
            return {"ok": False, "error": r.get("error"), "latency_ms": r.get("latency_ms")}
        data = r.get("data") or {}
        return {"ok": True, "latency_ms": r.get("latency_ms"),
                "device_id": data.get("device"), "site": data.get("site"),
                "checks": data.get("checks") or [], "queue": data.get("queue") or {},
                "services": data.get("services") or []}
    return {"peers": _run_parallel(_peer_map(peers, ids), one)}


def restart(peers, ids, unit):
    if unit not in S.RESTARTABLE or unit.startswith("gateway-web"):
        raise FleetError("不允许批量重启: %s" % unit)

    def one(peer):
        r = request(peer, "POST", "/api/services/%s/restart" % unit,
                    body={}, timeout=35)
        return {"ok": r["ok"], "error": r.get("error"),
                "latency_ms": r.get("latency_ms"), "result": r.get("data")}
    return {"unit": unit, "peers": _run_parallel(_peer_map(peers, ids), one)}


def _page_values(cfg, page, override=None):
    if isinstance(override, dict):
        return override
    if page == "slaves":
        return {"slaves": D._slave_defs(cfg)}
    if page == "rules":
        return {"rules": (cfg or {}).get("rules") or []}
    page_def = [p for p in pages() if p["id"] == page][0]
    out = {}
    for field in page_def.get("fields") or []:
        path = field["path"]
        value = get_path(cfg or {}, path, None)
        if value is not None:
            out[path] = value
    return out


def _peer_page(peer_cfg, page):
    if page == "slaves":
        return {"slaves": ((peer_cfg or {}).get("modbus") or {}).get("slaves") or []}
    if page == "rules":
        return {"rules": (peer_cfg or {}).get("rules") or []}
    page_def = [p for p in pages() if p["id"] == page][0]
    return dict((f["path"], get_path(peer_cfg or {}, f["path"], None))
                for f in page_def.get("fields") or [])


def _diff(old, new, path=""):
    out = []
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(set(old) | set(new)):
            p = "%s.%s" % (path, key) if path else str(key)
            out.extend(_diff(old.get(key), new.get(key), p))
            if len(out) >= 200:
                return out
        return out
    if isinstance(old, list) and isinstance(new, list):
        if json.dumps(old, ensure_ascii=False, sort_keys=True) == \
                json.dumps(new, ensure_ascii=False, sort_keys=True):
            return out
        return [{"path": path or ".", "old": old, "new": new}]
    if old != new:
        out.append({"path": path or ".", "old": old, "new": new})
    return out


def config_plan(peers, ids, page, cfg, values=None):
    if page not in PAGE_WHITELIST:
        raise FleetError("只允许下发 %s" % "/".join(PAGE_WHITELIST))
    master_values = _page_values(cfg, page, values)

    def one(peer):
        got = request(peer, "GET", "/api/config", timeout=5)
        if not got["ok"]:
            return {"ok": False, "error": got.get("error")}
        peer_cfg = (got.get("data") or {}).get("config") or {}
        peer_values = _peer_page(peer_cfg, page)
        diff = _diff(peer_values, master_values)
        val = request(peer, "POST", "/api/config/validate",
                      body={"page": page, "values": master_values}, timeout=8)
        if not val["ok"]:
            return {"ok": False, "error": val.get("error"), "diff": diff}
        clean = val.get("data") or {}
        if not clean.get("valid", False):
            return {"ok": False, "errors": clean.get("errors") or [],
                    "diff": diff}
        return {"ok": True, "diff": diff,
                "diff_count": len(diff),
                "clean": clean.get("clean"),
                "restart_units": clean.get("restart_units") or []}
    return {"page": page, "peers": _run_parallel(_peer_map(peers, ids), one),
            "values": master_values}


def config_push(peers, ids, page, cfg, values=None):
    if page not in PAGE_WHITELIST:
        raise FleetError("只允许下发 %s" % "/".join(PAGE_WHITELIST))
    master_values = _page_values(cfg, page, values)

    def one(peer):
        val = request(peer, "POST", "/api/config/validate",
                      body={"page": page, "values": master_values}, timeout=8)
        if not val["ok"]:
            return {"ok": False, "stage": "validate", "error": val.get("error")}
        vdata = val.get("data") or {}
        if not vdata.get("valid"):
            return {"ok": False, "stage": "validate",
                    "errors": vdata.get("errors") or []}
        saved = request(peer, "POST", "/api/config/save",
                        body={"page": page, "values": master_values}, timeout=15)
        if not saved["ok"]:
            return {"ok": False, "stage": "save", "error": saved.get("error")}
        sdata = saved.get("data") or {}
        units = sdata.get("restart_units") or []
        applied = []
        if units:
            ar = request(peer, "POST", "/api/config/apply",
                         body={"units": units}, timeout=40)
            if not ar["ok"]:
                return {"ok": False, "stage": "apply", "backup": sdata.get("backup"),
                        "error": ar.get("error"), "units": units}
            applied = (ar.get("data") or {}).get("results") or []
        ok = all(bool(x.get("ok")) for x in applied) if applied else True
        return {"ok": ok, "stage": "done", "backup": sdata.get("backup"),
                "units": units, "results": applied,
                "error": None if ok else "部分服务重启失败"}
    return {"page": page, "peers": _run_parallel(_peer_map(peers, ids), one),
            "values": master_values}


def config_rollback(peers, ids, backups):
    def one(peer):
        backup = (backups or {}).get(peer["id"])
        if not backup:
            return {"ok": False, "error": "缺少该 peer 的备份文件名"}
        r = request(peer, "POST", "/api/config/restore",
                    body={"file": backup}, timeout=15)
        if not r["ok"]:
            return {"ok": False, "stage": "restore", "error": r.get("error")}
        data = r.get("data") or {}
        units = data.get("restart_units") or []
        applied = []
        if units:
            ar = request(peer, "POST", "/api/config/apply",
                         body={"units": units}, timeout=40)
            if not ar["ok"]:
                return {"ok": False, "stage": "apply", "error": ar.get("error")}
            applied = (ar.get("data") or {}).get("results") or []
        return {"ok": True, "stage": "done", "restored": backup,
                "units": units, "results": applied}
    return {"peers": _run_parallel(_peer_map(peers, ids), one)}


def action(cfg, body):
    fleet = (cfg or {}).get("fleet") or {}
    if not _bool(fleet.get("enabled"), False):
        raise FleetError("网关集群未启用")
    peers = load_peers(cfg)
    name = str((body or {}).get("action") or "")
    ids = body.get("peers") or None
    if name in ("probe", "status"):
        return probe(peers, ids)
    if name == "diagnostics":
        return diagnostics(peers, ids)
    if name == "restart":
        return restart(peers, ids, str(body.get("unit") or ""))
    if name == "config_plan":
        return config_plan(peers, ids, str(body.get("page") or ""), cfg,
                           body.get("values"))
    if name == "config_push":
        return config_push(peers, ids, str(body.get("page") or ""), cfg,
                           body.get("values"))
    if name == "config_rollback":
        return config_rollback(peers, ids, body.get("backups") or {})
    raise FleetError("未知动作: %s" % name)
