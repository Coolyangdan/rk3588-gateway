#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""metrics 采集与 Prometheus 文本导出测试。"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "project", "gateway"))

from webui import metrics as M  # noqa: E402


class FakeDB:
    enabled = True

    def query(self, sql, args=None):
        return [{"severity": 3, "n": 2}, {"severity": 1, "n": 1}]


class MetricsTest(unittest.TestCase):
    def test_collect_injected_values(self):
        now = 1700000000
        data = M.collect(
            {"security": {"web": {"cert": ""}}, "mqtt": {}},
            db=FakeDB(), now=now,
            system={"hostname": "gw", "uptime_seconds": 123,
                    "cpu": {"percent": 12.5},
                    "memory": {"total_bytes": 1000, "used_bytes": 400,
                               "used_percent": 40.0},
                    "disk": {"total_bytes": 2000, "free_bytes": 500,
                             "used_percent": 75.0}},
            queue={"rows": 3, "oldest_ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 120)),
                   "bytes": 64, "percent": 10.0, "level": "warn",
                   "spool": {"bytes": 32}},
            units=[{"unit": "gateway-web", "active": "active"}],
            state={"slaves": {"a": {"online": True}, "b": {"online": False}}},
            backups={"count": 2, "last_age_seconds": 60, "last_file": "x"},
        )
        self.assertEqual(data["version"], "1.3.2")
        self.assertEqual(data["slaves"], {"total": 2, "online": 1})
        self.assertEqual(data["alerts"], {"total": 3, "high": 2, "medium": 0, "low": 1})
        self.assertEqual(data["queue"]["rows"], 3)
        self.assertEqual(data["queue"]["oldest_age_seconds"], 120)
        self.assertEqual(data["units"][0]["active"], "active")
        self.assertEqual(data["backups"]["count"], 2)
        self.assertEqual(data["memory"]["percent"], 40.0)
        self.assertEqual(data["disk"]["used_percent"], 75.0)

    def test_collect_tolerates_missing_inputs(self):
        data = M.collect({}, db=None, now=1700000000, system={}, queue={},
                         units=[], state={}, backups={})
        self.assertEqual(data["queue"]["rows"], 0)
        self.assertEqual(data["slaves"], {"total": 0, "online": 0})
        self.assertEqual(data["alerts"]["total"], 0)
        self.assertEqual(data["certs"], [])

    def test_prometheus_format_and_escaping(self):
        data = M.collect({}, db=None, now=1700000000,
                         system={"hostname": 'a"b', "cpu": {"percent": 1.5}},
                         queue={}, units=[], state={}, backups={})
        text = M.prometheus(data)
        self.assertIn("gateway_info{hostname=\"a\\\"b\",version=\"1.3.2\"} 1", text)
        self.assertIn("gateway_cpu_percent 1.5", text)
        self.assertIn("# TYPE gateway_queue_rows gauge", text)
        self.assertTrue(text.endswith("\n"))

    def test_queue_age_clamped_and_missing(self):
        now = 1700000000
        self.assertEqual(M._parse_ts(time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))), now)
        self.assertIsNone(M._parse_ts("bad"))
        data = M.collect({}, now=now, system={}, queue={"oldest_ts": "2030-01-01T00:00:00"},
                         units=[], state={}, backups={})
        self.assertEqual(data["queue"]["oldest_age_seconds"], 0)

    def test_backup_info(self):
        root = tempfile.mkdtemp(prefix="gw-metrics-")
        try:
            old = os.path.join(root, "bundle-old.tar.gz")
            new = os.path.join(root, "bundle-new.tar.gz")
            for p, ts in ((old, 100), (new, 200)):
                with open(p, "wb") as f:
                    f.write(b"x")
                os.utime(p, (ts, ts))
            got = M.backup_info(root, now=260)
            self.assertEqual(got["count"], 2)
            self.assertEqual(got["last_file"], new)
            self.assertEqual(got["last_age_seconds"], 60)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_cert_missing(self):
        self.assertIsNone(M.cert_expires_in_days("/no/such/cert.pem"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
