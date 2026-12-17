#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""板端 HMI 的 HTTP 客户端：只访问回环 127.0.0.1:8080，带 X-GW-Board 头。"""
import json
import urllib.error
import urllib.request

BOARD_HEADER = {"X-GW-Board": "1"}


class ApiError(Exception):
    def __init__(self, code, message, status=0, extra=None):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra or {}

    def __str__(self):
        return "%s: %s" % (self.code, self.message)


class ApiClient(object):
    def __init__(self, base="http://127.0.0.1:8080", timeout=4.0):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def request(self, method, path, body=None):
        data = None
        headers = dict(BOARD_HEADER)
        headers["Accept"] = "application/json"
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw.decode("utf-8"))
                err = payload.get("error") or {}
            except Exception:
                err = {}
            raise ApiError(err.get("code") or "HTTP_%d" % exc.code,
                           err.get("message") or "请求失败", exc.code, extra=err)
        except Exception as exc:
            raise ApiError("UNREACHABLE", "无法连接网关服务: %s" % exc, 0)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ApiError("BAD_RESPONSE", "网关返回无法解析", 0)
        if not payload.get("ok"):
            err = payload.get("error") or {}
            raise ApiError(err.get("code") or "ERROR", err.get("message") or "未知错误",
                           0, extra=err)
        return payload.get("data")

    def get(self, path):
        return self.request("GET", path)

    def get_bytes(self, path):
        """读取二进制资源（实时相机 JPEG）；仍只访问回环并带板端头。"""
        headers = dict(BOARD_HEADER)
        headers["Accept"] = "image/jpeg"
        req = urllib.request.Request(self.base + path, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raise ApiError("HTTP_%d" % exc.code, "资源请求失败", exc.code)
        except Exception as exc:
            raise ApiError("UNREACHABLE", "无法连接网关服务: %s" % exc, 0)

    def post(self, path, body=None):
        return self.request("POST", path, body or {})

    def healthy(self):
        try:
            data = self.get("/api/health")
            return bool(data and data.get("status") == "ok")
        except ApiError:
            return False

    def bootstrap(self):
        return self.get("/api/board/bootstrap")

    def slave(self, slave_id):
        return self.get("/api/slaves/%s" % slave_id)

    def history(self, slave_id, limit=30):
        return self.get("/api/slaves/%s/history?limit=%d" % (slave_id, limit))

    def alerts(self, limit=50):
        return self.get("/api/alerts?limit=%d" % limit)

    def ack_alerts(self, ids):
        """板端批量确认报警，返回 {"requested": n, "acked": k}。"""
        return self.post("/api/board/alerts/ack", {"ids": list(ids)})

    def clear_alerts(self, ids):
        """板端批量清除报警，返回 {"requested": n, "deleted": k}。"""
        return self.post("/api/board/alerts/delete", {"ids": list(ids)})

    def ack_alert(self, alert_id):
        """兼容单条确认：内部走批量端点。"""
        return self.ack_alerts([alert_id])

    def save_settings(self, settings):
        return self.post("/api/board/bootstrap", {"settings": settings})

    def pin_verify(self, pin):
        return self.post("/api/board/pin/verify", {"pin": pin})
