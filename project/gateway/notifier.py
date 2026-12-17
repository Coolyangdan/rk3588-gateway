#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""报警外发：把新报警/恢复事件 POST 到配置的 webhook。

设计约束：采集主循环绝不能被网络阻塞。notify() 只入队，独立 daemon 线程发送；
webhook 为空时直接丢弃；失败只记日志，不重试（报警正文仍写数据库）。
"""
import json
import queue
import threading
import time
import urllib.request

from common import get_logger

log = get_logger("notifier")


class Notifier(object):
    def __init__(self, cfg=None, poster=None):
        sec = ((cfg or {}).get("security") or {}).get("alert") or {}
        self.url = str(sec.get("webhook_url") or "").strip()
        try:
            self.min_severity = int(sec.get("min_severity", 3))
        except (TypeError, ValueError):
            self.min_severity = 3
        try:
            self.timeout = float(sec.get("timeout", 5))
        except (TypeError, ValueError):
            self.timeout = 5.0
        self._poster = poster or self._post
        self._q = queue.Queue(maxsize=200)
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self.sent = 0
        self.failed = 0

    def enabled(self):
        return bool(self.url)

    def notify(self, event):
        """非阻塞入队。event 至少包含 severity/message/ts；低等级/未配置直接忽略。"""
        if not self.enabled():
            return False
        try:
            severity = int((event or {}).get("severity", 2))
        except (TypeError, ValueError):
            severity = 2
        if severity < self.min_severity:
            return False
        self._ensure_started()
        try:
            self._q.put_nowait(dict(event or {}))
            return True
        except queue.Full:
            log.warning("报警外发队列已满，丢弃: %s", (event or {}).get("message"))
            return False

    def _ensure_started(self):
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="alert-notifier",
                                                daemon=True)
                self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                event = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if self._poster(self.url, event, self.timeout):
                    self.sent += 1
            except Exception as exc:
                self.failed += 1
                log.warning("报警外发失败: %s", exc)

    def _post(self, url, event, timeout):
        body = json.dumps(event, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json; charset=utf-8")
        req.add_header("User-Agent", "gateway-notifier/1.0")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= int(resp.status) < 300

    def stop(self, timeout=2):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)


def build_event(event, kind=None):
    """把报警行/恢复行归一成 webhook JSON。"""
    item = dict(event or {})
    if kind:
        item["event"] = kind
    item.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%S"))
    return item
