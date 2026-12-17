#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MySQL 异步写入线程: 采集历史 / 报警。

为什么要异步:
- control 的轮询周期是 1 秒，不能被 MySQL 抖动拖慢；
- MySQL 不可用时不能丢数据 —— 先写本地 spool（JSONL，上限 200MB），
  恢复后自动补写，且补写顺序按天文件从旧到新。

只负责 slave_history / alerts。审计与接口调用记录由 Web 请求
路径同步写（auth.audit / auth.record_api_call）。
"""
import json
import os
import queue
import threading
import time

from db import get_database

try:
    from common import SPOOL_DIR, get_logger
except ImportError:  # 单测/独立运行
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from common import SPOOL_DIR, get_logger

HISTORY_SQL = (
    "INSERT INTO slave_history (ts, slave_id, temperature, pressure, level, raw) "
    "VALUES (%s, %s, %s, %s, %s, %s)")
ALERT_SQL = (
    "INSERT INTO alerts (ts, slave_id, rule_name, level, severity, message, value, "
    "fingerprint, first_seen, last_seen, `count`) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)")
ALERT_UPDATE_SQL = (
    "UPDATE alerts SET last_seen=%s, `count`=%s, cleared_at=%s "
    "WHERE fingerprint=%s AND cleared_at IS NULL")


class DBWriter(threading.Thread):
    def __init__(self, db=None, spool_dir=None, max_spool_mb=200, logger=None):
        super().__init__(name="db-writer", daemon=True)
        self.db = db or get_database()
        self.spool_dir = spool_dir or SPOOL_DIR
        self.max_spool_bytes = int(max_spool_mb) * 1024 * 1024
        self.log = logger or get_logger("dbwriter")
        self._q = queue.Queue(maxsize=10000)
        self._stop = threading.Event()
        self._started_flag = False
        self._start_lock = threading.Lock()
        self._spool_lock = threading.Lock()
        self._warn_ts = 0.0
        self._db_down = False
        self.written = 0
        self.spooled = 0

    # ---------------- 调用方接口 ----------------
    def submit(self, kind, row):
        """kind: history | alert。非阻塞：队列满时直接落 spool，绝不阻塞采集。"""
        if kind not in ("history", "alert", "alert_update"):
            raise ValueError("未知写入类型: %s" % kind)
        self._ensure_started()
        try:
            self._q.put_nowait((kind, row))
            return True
        except queue.Full:
            return self._spool(kind, row)

    def stop(self, timeout=5):
        self._stop.set()
        if self._started_flag:
            self.join(timeout)

    # ---------------- 线程主体 ----------------
    def _ensure_started(self):
        with self._start_lock:
            if not self._started_flag:
                self.start()
                self._started_flag = True

    def run(self):
        while not self._stop.is_set():
            try:
                kind, row = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            self._write_or_spool(kind, row)
            self._flush_spool_once()

    def _write_or_spool(self, kind, row):
        sql, args = self._sql_args(kind, row)
        try:
            self.db.execute(sql, args)
            self.written += 1
            if self._db_down:
                self.log.info("MySQL 恢复，继续写入")
                self._db_down = False
        except Exception as exc:
            self._db_down = True
            self._spool(kind, row)
            self._warn("MySQL 写入失败，转 spool: %s", exc)

    @classmethod
    def _sql_args(cls, kind, row):
        if kind == "history":
            return HISTORY_SQL, cls._history_args(row)
        if kind == "alert":
            return ALERT_SQL, cls._alert_args(row)
        if kind == "alert_update":
            return ALERT_UPDATE_SQL, cls._alert_update_args(row)
        raise ValueError("未知写入类型: %s" % kind)

    @staticmethod
    def _history_args(row):
        return (
            row.get("ts") or time.strftime("%Y-%m-%d %H:%M:%S"),
            row.get("slave_id", "slave-1"),
            row.get("temperature"), row.get("pressure"),
            int(row.get("level", 0)),
            json.dumps(row.get("raw"), ensure_ascii=False) if row.get("raw") is not None else None,
        )

    @staticmethod
    def _alert_args(row):
        ts = row.get("ts") or time.strftime("%Y-%m-%d %H:%M:%S")
        return (
            ts,
            row.get("slave_id", "slave-1"),
            row.get("rule_name", "unknown"),
            int(row.get("level", 1)),
            int(row.get("severity", 2)),
            row.get("message"),
            row.get("value"),
            row.get("fingerprint"),
            row.get("first_seen") or ts,
            row.get("last_seen") or ts,
            int(row.get("count", 1)),
        )

    @staticmethod
    def _alert_update_args(row):
        return (
            row.get("last_seen") or time.strftime("%Y-%m-%d %H:%M:%S"),
            int(row.get("count", 1)),
            row.get("cleared_at"),
            row.get("fingerprint"),
        )

    # ---------------- spool ----------------
    def _spool_path(self, day=None):
        day = day or time.strftime("%Y%m%d")
        return os.path.join(self.spool_dir, "db-%s.jsonl" % day)

    def _spool(self, kind, row):
        try:
            os.makedirs(self.spool_dir, exist_ok=True)
            line = json.dumps({"kind": kind, "row": row}, ensure_ascii=False)
            with self._spool_lock:
                with open(self._spool_path(), "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                self.spooled += 1
                self._enforce_spool_cap()
            return True
        except Exception as exc:
            self._warn("spool 写入失败: %s", exc)
            return False

    def _spool_files(self):
        try:
            names = [n for n in os.listdir(self.spool_dir)
                     if n.startswith("db-") and n.endswith(".jsonl")]
        except OSError:
            return []
        return [os.path.join(self.spool_dir, n) for n in sorted(names)]

    def _enforce_spool_cap(self):
        files = self._spool_files()
        total = sum(os.path.getsize(p) for p in files if os.path.exists(p))
        while files and total > self.max_spool_bytes:
            oldest = files.pop(0)
            try:
                total -= os.path.getsize(oldest)
                os.remove(oldest)
                self.log.warning("spool 超过上限，丢弃最老文件 %s", oldest)
            except OSError:
                break

    def _flush_spool_once(self):
        """每次成功写入后补一个 spool 文件（最多一个，避免长时间占用写线程）。"""
        files = self._spool_files()
        if not files:
            return
        path = files[0]
        tmp = path + ".flushing"
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
            os.replace(path, tmp)
        except OSError:
            return
        failed = 0
        with open(tmp, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    kind = item["kind"]
                    sql, args = self._sql_args(kind, item["row"])
                    self.db.execute(sql, args)
                    self.written += 1
                except Exception as exc:
                    failed += 1
                    self._warn("spool 补写失败: %s", exc)
                    break
        if failed:
            # 放回去，下轮再试；已写部分会重复，靠 spool 文件整体重放保证不丢
            try:
                os.replace(tmp, path)
            except OSError:
                pass
        else:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def spool_depth(self):
        files = self._spool_files()
        return sum(os.path.getsize(p) for p in files if os.path.exists(p))

    def _warn(self, fmt, *args):
        now = time.time()
        if now - self._warn_ts > 30:
            self.log.warning(fmt, *args)
            self._warn_ts = now
