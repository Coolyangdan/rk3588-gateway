#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务端 Web 控制台：HTTP 入口（标准库 http.server）。

职责: 路由匹配 / 静态文件 / 会话与 CSRF / RBAC / 统一 JSON 包络 / 调用记录。
页面与接口同源，默认 http://0.0.0.0:8080；板端 HMI 访问 127.0.0.1:8080。
"""
import argparse
import copy
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import socket
import ssl
import sys
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

GATEWAY_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, GATEWAY_DIR)

import auth as A
try:
    from . import handlers
except ImportError:
    import handlers
try:
    from . import fleet as FLEET
    from . import metrics as METRICS
except ImportError:
    import fleet as FLEET
    import metrics as METRICS
from common import get_logger, load_config
from db import get_database

WEBUI_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(WEBUI_DIR, "static")
COOKIE_NAME = "gw_session"
# OTA 包以 base64 放进 JSON（包上限 16MB 时约 22MB），留余量到 24MB。
MAX_BODY = 24 * 1024 * 1024
# 会话校验结果短缓存：实时画面轮询频繁，避免每帧都查一次 MySQL。
_SESSION_CACHE = {}
_SESSION_CACHE_LOCK = threading.Lock()
_SESSION_CACHE_TTL = 1.5
STARTED = time.time()
STARTED_ISO = time.strftime("%Y-%m-%dT%H:%M:%S")


_CONFIG_CACHE = {"key": None, "cfg": None}
_CONFIG_CACHE_LOCK = threading.Lock()


def _load_config_cached(path):
    """按配置文件 mtime/size 缓存配置，避免每个 HTTP 请求重解析 YAML。

    返回深拷贝：后续处理器即使修改配置字典，也不会污染缓存或其它请求。
    配置文件被原子替换或改写后，mtime_ns/size 变化会自动重新读取。
    """
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return load_config(path)
    with _CONFIG_CACHE_LOCK:
        if _CONFIG_CACHE["key"] == key:
            return copy.deepcopy(_CONFIG_CACHE["cfg"])
    cfg = load_config(path)
    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE["key"] = key
        _CONFIG_CACHE["cfg"] = cfg
    return copy.deepcopy(cfg)


def _json_default(value):
    """MySQL 的 DATETIME / DECIMAL 直接进 JSON 会 500，这里统一转成字符串/数字。"""
    import datetime
    import decimal
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat(sep=" ") if isinstance(value, datetime.datetime) else value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return str(value)
log = get_logger("webui.app")

_MATCHERS = []
for _entry in handlers.ROUTES:
    pattern = re.sub(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", r"(?P<\1>[^/]+)", _entry["path"])
    _MATCHERS.append((re.compile("^%s$" % pattern), _entry))
_API_BY_KEY = {}
try:
    from api_registry import API_ROUTES
    for _row in API_ROUTES:
        _API_BY_KEY[(_row["method"], _row["path"])] = _row["name"]
except Exception:
    pass

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


class Ctx(object):
    def __init__(self, handler, method, path, query, body, cfg, config_path):
        self.handler = handler
        self.method = method
        self.path = path
        self.query = query
        self.body = body
        self.cfg = cfg
        self.config_path = config_path
        self.db = get_database(cfg)
        self.session = None
        self.user = None
        self.role = None
        self.ip = handler.client_address[0] if handler.client_address else ""
        self.board = handler.is_board_request()
        self.fleet = False
        self.request_id = handler.headers.get("X-Request-Id") or uuid.uuid4().hex[:16]
        self.started = STARTED
        self.started_iso = STARTED_ISO
        self.python = sys.version.split()[0]
        self._set_cookie = None
        self._clear_cookie = False

    @property
    def user_id(self):
        return (self.user or {}).get("id")

    @property
    def username(self):
        return (self.user or {}).get("username")

    def database(self):
        return self.db

    def log(self, message):
        log.info("[%s] %s", self.request_id, message)

    def set_cookie(self, sid):
        self._set_cookie = sid

    def clear_cookie(self):
        self._clear_cookie = True


class GatewayHandler(BaseHTTPRequestHandler):
    server_version = "GatewayWeb/0.3"
    protocol_version = "HTTP/1.1"

    # 由 Server 注入
    config_path = handlers.CONFIG_PATH

    def setup(self):
        BaseHTTPRequestHandler.setup(self)
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    # ---------------- 基础 ----------------
    def is_board_request(self):
        if self.client_address and self.client_address[0] not in ("127.0.0.1", "::1"):
            return False
        return self.headers.get(handlers.BOARD_HEADER) == "1"

    def _send(self, status, payload, content_type="application/json; charset=utf-8",
              extra_headers=None):
        raw = payload if isinstance(payload, bytes) else \
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                       default=_json_default).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        if getattr(self.server, "tls", False):
            self.send_header("Strict-Transport-Security", "max-age=31536000")
            self.send_header("Content-Security-Policy", "default-src 'self'")
        if content_type.startswith("text/html"):
            self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status, data=None, error=None, extra_headers=None):
        if error is None:
            payload = {"ok": True, "data": data}
        else:
            payload = {"ok": False, "error": error}
        self._send(status, payload, extra_headers=extra_headers)

    def _api_error(self, code, message, status=400, fields=None, extra=None):
        error = {"code": code, "message": message, "fields": fields or []}
        if extra:
            error.update(extra)
        self._json(status, error=error)

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise handlers.ApiError("BAD_REQUEST", "Content-Length 非法", 400)
        if length > MAX_BODY:
            raise handlers.ApiError("PAYLOAD_TOO_LARGE",
                                    "请求体超过 %dMB" % (MAX_BODY // (1024 * 1024)), 413)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" not in ctype:
            raise handlers.ApiError("BAD_REQUEST", "需要 application/json", 415)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise handlers.ApiError("BAD_REQUEST", "JSON 解析失败", 400)
        if not isinstance(body, dict):
            raise handlers.ApiError("BAD_REQUEST", "请求体必须是对象", 400)
        return body

    # ---------------- HTTP 方法 ----------------
    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_PATCH(self):
        self._handle("PATCH")

    # ---------------- 分发 ----------------
    def _handle(self, method):
        if getattr(self.server, "admin", False) and not self._admin_allowed():
            self._api_error("FORBIDDEN", "管理接口仅允许管理网段访问", 403)
            return
        started = time.time()
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = dict((k, v[-1]) for k, v in parse_qs(parsed.query, keep_blank_values=True).items())
        if path == "/metrics":
            self._serve_metrics()
            return
        if not path.startswith("/api/"):
            self._serve_static(path)
            return
        match, entry = None, None
        for regex, candidate in _MATCHERS:
            if candidate["method"] != method:
                continue
            m = regex.match(path)
            if m:
                match, entry = m, candidate
                break
        if entry is None:
            allowed = [e["method"] for r, e in _MATCHERS if r.match(path)]
            if allowed:
                self._api_error("METHOD_NOT_ALLOWED", "允许: %s" % ", ".join(allowed), 405)
            else:
                self._api_error("NOT_FOUND", "接口不存在: %s" % path, 404)
            return

        try:
            body = self._read_body() if method in ("POST", "PUT", "DELETE", "PATCH") else {}
            cfg = self._load_cfg()
            ctx = Ctx(self, method, path, query, body, cfg, self.config_path)
            self._authorize(ctx, entry, match.groupdict(), path)
            result = entry["handler"](ctx, **(match.groupdict() or {}))
            if (method, path) in (("POST", "/api/auth/logout"),
                                  ("POST", "/api/auth/change-password")):
                with _SESSION_CACHE_LOCK:
                    _SESSION_CACHE.clear()
            self._emit_result(ctx, result)
            self._record(ctx, path, 200 if not isinstance(result, handlers.FilePayload) else 200,
                         int((time.time() - started) * 1000))
        except handlers.ApiError as exc:
            self._api_error(exc.code, exc.message, exc.status, exc.fields,
                            extra=exc.extra)
            self._record_safe(path, exc.status, int((time.time() - started) * 1000), exc.code)
        except A.AuthError as exc:
            self._api_error(exc.code, exc.message, exc.status)
            self._record_safe(path, exc.status, int((time.time() - started) * 1000), exc.code)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            log.error("接口异常 %s %s: %s\n%s", method, path, exc, traceback.format_exc())
            self._api_error("INTERNAL_ERROR", "服务器内部错误", 500)
            self._record_safe(path, 500, int((time.time() - started) * 1000), "INTERNAL_ERROR")

    def _load_cfg(self):
        try:
            return _load_config_cached(self.config_path)
        except Exception as exc:
            raise handlers.ApiError("CONFIG_INVALID", "配置读取失败: %s" % exc, 500)

    def _authorize(self, ctx, entry, params, path=None):
        permission = entry.get("permission") or "admin"
        key = (entry["method"], entry["path"])
        path = path or self.path.split("?", 1)[0]
        sid = self._cookie()
        if ctx.db.enabled:
            try:
                ctx.session = self._session_lookup(ctx.db, sid) if sid else None
            except Exception as exc:
                log.warning("会话查询失败: %s", exc)
                ctx.session = None
        if ctx.session:
            ctx.user = dict((k, ctx.session.get(k)) for k in (
                "user_id", "username", "display_name", "role", "must_change_password"))
            ctx.user["id"] = ctx.user.pop("user_id")
            ctx.role = ctx.user.get("role")

        # 集群 peer 认证：仅白名单接口，共享令牌；不创建会话、不校验 CSRF。
        if FLEET.authenticate(ctx.cfg, self.headers, entry["method"], path):
            ctx.fleet = True
            ctx.user = {"id": 0, "username": "fleet",
                        "display_name": "集群控制台", "role": "admin"}
            ctx.role = "admin"

        # CSRF：写操作且有用 cookie 会话时校验
        if entry["method"] in ("POST", "PUT", "DELETE", "PATCH") and \
                key not in (("POST", "/api/auth/login"),
                            ("POST", "/api/board/bootstrap"),
                            ("POST", "/api/board/pin/verify"),
                            ("POST", "/api/board/alerts/ack"),
                            ("POST", "/api/board/alerts/delete")):
            if ctx.fleet:
                pass
            elif ctx.session:
                token = (self.headers.get("X-GW-CSRF")
                         or self.headers.get("X-CSRF-Token") or "")
                if not token or token != ctx.session.get("csrf_token"):
                    raise handlers.ApiError("CSRF_INVALID", "CSRF 令牌缺失或不匹配", 403)
            elif permission not in ("public",):
                raise handlers.ApiError("AUTH_REQUIRED", "请先登录", 401)

        if permission == "public":
            return
        if permission == "board":
            if not ctx.board:
                if self.headers.get("X-GW-Board"):
                    raise handlers.ApiError("FORBIDDEN", "板端接口仅限本机回环", 403)
                raise handlers.ApiError("AUTH_REQUIRED", "板端接口仅限本机回环 + X-GW-Board", 401)
            return
        if permission == "board_or_viewer" and ctx.board:
            return
        if not ctx.session:
            raise handlers.ApiError("AUTH_REQUIRED", "请先登录", 401)
        need = handlers.RANK.get(permission, 3)
        have = handlers.RANK.get(ctx.role or "", 0)
        if have < need:
            raise handlers.ApiError("FORBIDDEN", "权限不足: 需要 %s" % permission, 403)
        if ctx.user.get("must_change_password") and \
                (entry["method"], entry["path"]) not in handlers.MUST_CHANGE_ALLOW:
            raise handlers.ApiError("PASSWORD_CHANGE_REQUIRED", "请先修改初始密码", 403)

    def _session_lookup(self, db, sid):
        now = time.time()
        with _SESSION_CACHE_LOCK:
            item = _SESSION_CACHE.get(sid)
            if item and item[2] > now:
                return item[0]
        sess = A.get_session(db, sid)
        if sess:
            with _SESSION_CACHE_LOCK:
                _SESSION_CACHE[sid] = (sess, now, now + _SESSION_CACHE_TTL)
                if len(_SESSION_CACHE) > 256:
                    for key in [k for k, v in _SESSION_CACHE.items() if v[2] <= now]:
                        _SESSION_CACHE.pop(key, None)
        return sess

    def _admin_allowed(self):
        nets = getattr(self.server, "allowed_nets", None) or []
        if not nets:
            return True
        try:
            addr = ipaddress.ip_address((self.client_address or [""])[0])
        except ValueError:
            return False
        return any(addr in net for net in nets)

    def _cookie(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE_NAME:
                return value
        return None

    def _emit_result(self, ctx, result):
        headers = {}
        if ctx._clear_cookie:
            headers["Set-Cookie"] = ("%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax%s"
                                     % (COOKIE_NAME, "; Secure" if getattr(self.server, "tls", False) else ""))
        elif ctx._set_cookie:
            headers["Set-Cookie"] = ("%s=%s; Path=/; Max-Age=43200; HttpOnly; SameSite=Lax%s"
                                     % (COOKIE_NAME, ctx._set_cookie,
                                        "; Secure" if getattr(self.server, "tls", False) else ""))
        if isinstance(result, handlers.FilePayload):
            self._send_file(result, headers)
            return
        body = result if result is not None else {}
        self._json(200, body, extra_headers=headers or None)

    def _send_file(self, payload, headers):
        try:
            with open(payload.path, "rb") as f:
                raw = f.read()
        except OSError:
            self._api_error("NOT_FOUND", "文件不存在", 404)
            return
        self._send(200, raw, content_type=payload.content_type,
                   extra_headers=headers or None)

    def _record_safe(self, path, status, duration_ms, error_code=None):
        if path == "/api/detect/frame":
            return
        try:
            cfg = _load_config_cached(self.config_path)
            db = get_database(cfg)
            if not db.enabled:
                return
            name = None
            for (m, p), api_name in _API_BY_KEY.items():
                if p == path:
                    name = api_name
                    break
            A.record_api_call_safe(db, self.command, path, status, duration_ms,
                                   ip=self.client_address[0] if self.client_address else None,
                                   api_name=name, error_code=error_code)
        except Exception:
            pass

    def _record(self, ctx, path, status, duration_ms):
        if not ctx.db.enabled or path in ("/api/health", "/api/version", "/api/detect/frame"):
            return
        name = None
        try:
            for (m, p), api_name in _API_BY_KEY.items():
                if p == path:
                    name = api_name
                    break
        except Exception:
            pass
        try:
            A.record_api_call_safe(ctx.db, ctx.method, path, status, duration_ms,
                                   user_id=ctx.user_id, ip=ctx.ip,
                                   api_name=name, request_id=ctx.request_id)
        except Exception:
            pass

    # ---------------- 静态文件 ----------------
    def _serve_metrics(self):
        """Prometheus 抓取口: 默认关闭；远程必须 Bearer token，回环可免 token。"""
        try:
            cfg = _load_config_cached(self.config_path)
            sec = (cfg.get("security") or {})
            if not sec.get("metrics_enabled"):
                self._send(404, b"metrics disabled\n",
                           content_type="text/plain; charset=utf-8",
                           extra_headers={"Cache-Control": "no-store"})
                return
            token = str(sec.get("metrics_token") or "")
            if token:
                auth = self.headers.get("Authorization") or ""
                supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                if not supplied or not hmac.compare_digest(supplied, token):
                    self._send(401, b"unauthorized\n",
                               content_type="text/plain; charset=utf-8",
                               extra_headers={"WWW-Authenticate": "Bearer"})
                    return
            else:
                try:
                    addr = ipaddress.ip_address((self.client_address or [""])[0])
                except ValueError:
                    addr = None
                if addr is None or not addr.is_loopback:
                    self._send(403, b"metrics token required for remote access\n",
                               content_type="text/plain; charset=utf-8")
                    return
            data = METRICS.collect(cfg, db=get_database(cfg))
            self._send(200, METRICS.prometheus(data).encode("utf-8"),
                       content_type="text/plain; version=0.0.4; charset=utf-8",
                       extra_headers={"Cache-Control": "no-store"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            log.error("metrics 导出失败: %s", exc)
            try:
                self._send(500, b"metrics error\n",
                           content_type="text/plain; charset=utf-8")
            except Exception:
                pass

    def _serve_static(self, path):
        if path in ("/", "/index.html"):
            target = os.path.join(STATIC_DIR, "index.html")
        elif path == "/favicon.ico":
            self._send(204, b"", content_type="image/x-icon")
            return
        elif path.startswith("/static/"):
            rel = path[len("/static/"):]
            target = os.path.realpath(os.path.join(STATIC_DIR, rel))
            root = os.path.realpath(STATIC_DIR)
            if os.path.commonpath([target, root]) != root:
                self._api_error("FORBIDDEN", "静态路径越界", 403)
                return
        else:
            self._api_error("NOT_FOUND", "路径不存在", 404)
            return
        if not os.path.isfile(target):
            self._api_error("NOT_FOUND", "文件不存在", 404)
            return
        ext = os.path.splitext(target)[1].lower()
        ctype = MIME.get(ext) or mimetypes.guess_type(target)[0] or "application/octet-stream"
        try:
            with open(target, "rb") as f:
                raw = f.read()
        except OSError:
            self._api_error("NOT_FOUND", "文件读取失败", 404)
            return
        headers = {"Cache-Control": "no-store"} if ext in (".html", ".js", ".css") else None
        self._send(200, raw, content_type=ctype, extra_headers=headers)


class GatewayServer(object):
    """双监听：回环 HTTP 给 HMI/本机，可选 HTTPS 管理口给外部浏览器。

    管理口只接受 security.web.allowed_cidrs；证书/私钥缺失时直接启动失败，
    避免“以为开了 HTTPS 实际还是明文”。
    """

    def __init__(self, host="127.0.0.1", port=8080, config_path=None, admin=None):
        self.config_path = config_path or handlers.CONFIG_PATH
        self.host, self.port = host, port
        self.httpd = ThreadingHTTPServer((host, port), self._handler_class())
        self.httpd.daemon_threads = True
        self.httpd.tls = False
        self.httpd.admin = False
        self.admin = None
        self._thread = None
        if admin:
            self.admin = self._make_admin(admin)

    def _handler_class(self):
        config_path = self.config_path

        class Bound(GatewayHandler):
            pass
        Bound.config_path = config_path
        return Bound

    def _make_admin(self, spec):
        host = spec.get("host") or "127.0.0.1"
        port = int(spec.get("port") or 8443)
        cert, key = spec.get("cert"), spec.get("key")
        if not cert or not key or not (os.path.isfile(cert) and os.path.isfile(key)):
            raise RuntimeError("HTTPS 证书/私钥不存在: %s %s" % (cert, key))
        httpd = ThreadingHTTPServer((host, port), self._handler_class())
        httpd.daemon_threads = True
        httpd.tls = True
        httpd.admin = True
        nets = []
        for raw in str(spec.get("allowed_cidrs") or "").split(","):
            raw = raw.strip()
            if not raw:
                continue
            try:
                nets.append(ipaddress.ip_network(raw, strict=False))
            except ValueError:
                log.warning("忽略非法管理网段: %s", raw)
        httpd.allowed_nets = nets
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cert, key)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        log.info("管理口 HTTPS 监听 https://%s:%d（允许 %s）", host, port,
                 ",".join(str(n) for n in nets) or "全部")
        return httpd

    def serve_forever(self):
        if self.admin is not None:
            self._thread = threading.Thread(target=self.admin.serve_forever,
                                            name="web-admin", daemon=True)
            self._thread.start()
        return self.httpd.serve_forever()

    def shutdown(self):
        for srv in (self.httpd, self.admin):
            if srv is not None:
                try:
                    srv.shutdown()
                except Exception:
                    pass
                try:
                    srv.server_close()
                except Exception:
                    pass


def _admin_spec(cfg, config_path):
    sec = ((cfg.get("security") or {}).get("web") or {})
    if not sec.get("enabled"):
        return None
    return {
        "host": sec.get("host") or "127.0.0.1",
        "port": int(sec.get("port") or 8443),
        "cert": sec.get("cert") or "/etc/gateway/tls/web.crt",
        "key": sec.get("key") or "/etc/gateway/tls/web.key",
        "allowed_cidrs": sec.get("allowed_cidrs") or "127.0.0.1/32",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="网关 Web 控制台")
    parser.add_argument("--host", default=os.environ.get("GATEWAY_WEB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GATEWAY_WEB_PORT", "8080")))
    parser.add_argument("--config", default=handlers.CONFIG_PATH)
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except Exception as exc:
        log.error("配置读取失败: %s", exc)
        return 2
    spec = _admin_spec(cfg, args.config)
    try:
        server = GatewayServer(args.host, args.port, args.config, spec)
    except Exception as exc:
        log.error("gateway-web 启动失败: %s", exc)
        return 2
    log.info("gateway-web 启动于 http://%s:%d (config=%s)", args.host, args.port, args.config)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0

if __name__ == "__main__":
    sys.exit(main())
