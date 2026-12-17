#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""maintenance bundle/restore 单元测试。"""
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "project", "gateway"))

import maintenance as M  # noqa: E402


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(data, bytes) else "w"
    with open(path, mode) as f:
        f.write(data)


class MaintenanceTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="gw-maint-")
        self.out = os.path.join(self.base, "backups")
        write(os.path.join(self.base, "etc/gateway/config.yaml"), "server:\n  port: 8080\n")
        write(os.path.join(self.base, "var/lib/gateway/state.json"),
              json.dumps({"slaves": {"slave-1": {"temperature": 23.5}}}))
        write(os.path.join(self.base, "etc/gateway/tls/server.crt"), "CERT")
        write(os.path.join(self.base, "etc/gateway/tls/server.key"), "PRIVATE")
        self.conf = {"enabled": False, "host": "127.0.0.1", "port": 3306,
                     "user": "gw", "password": "", "name": "gateway"}

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def make_bundle(self):
        return M.bundle(cfg={}, conf=self.conf, base=self.base,
                        out_dir=self.out, include_db=False)

    def test_bundle_lists_and_excludes_private_key(self):
        result = self.make_bundle()
        self.assertTrue(os.path.isfile(result["file"]))
        self.assertEqual(result["files"], 3)
        self.assertFalse(result["database"])
        with tarfile.open(result["file"], "r:gz") as tf:
            names = tf.getnames()
        self.assertIn("manifest.json", names)
        self.assertIn("etc/gateway/config.yaml", names)
        self.assertIn("etc/gateway/tls/server.crt", names)
        self.assertNotIn("etc/gateway/tls/server.key", names)
        self.assertTrue(all(".key" not in n for n in names))
        self.assertEqual(len(M.list_bundles(self.out)), 1)

    def test_restore_validates_without_apply(self):
        result = self.make_bundle()
        target = os.path.join(self.base, "restore")
        got = M.restore_bundle(result["file"], target)
        self.assertTrue(got["ok"])
        self.assertFalse(got["applied"])
        self.assertEqual(got["files"], 3)
        with open(os.path.join(target, "etc/gateway/config.yaml")) as f:
            self.assertIn("8080", f.read())

    def test_restore_rejects_path_traversal(self):
        path = os.path.join(self.base, "bad.tar.gz")
        with tarfile.open(path, "w:gz") as tf:
            info = tarfile.TarInfo("../evil")
            data = b"x"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        with self.assertRaises(RuntimeError):
            M.restore_bundle(path, os.path.join(self.base, "out-bad"))

    def test_restore_rejects_tampered_payload(self):
        result = self.make_bundle()
        tampered = os.path.join(self.base, "tampered.tar.gz")
        with tarfile.open(result["file"], "r:gz") as src, \
                tarfile.open(tampered, "w:gz") as dst:
            for member in src.getmembers():
                data = src.extractfile(member).read() if member.isfile() else None
                if member.name == "etc/gateway/config.yaml":
                    data = b"evil: true\n"
                    member.size = len(data)
                if data is None:
                    dst.addfile(member)
                else:
                    dst.addfile(member, io.BytesIO(data))
        with self.assertRaises(RuntimeError):
            M.restore_bundle(tampered, os.path.join(self.base, "out-tamper"))

    def test_root_is_absolute(self):
        self.assertEqual(M._root("", "/etc/gateway"), "/etc/gateway")
        self.assertEqual(M._root("/tmp/x", "/etc/gateway"), os.path.join("/tmp/x", "etc/gateway"))

    def test_cleanup_uses_cursor_from_connection(self):
        executed = []

        class Cursor:
            rowcount = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                executed.append(sql)
                self.rowcount = 0

            def fetchone(self):
                return {"n": 0}

        class Conn:
            def cursor(self):
                return Cursor()

        class Db:
            def transaction(self):
                class Tx:
                    def __enter__(self):
                        return Conn()

                    def __exit__(self, *exc):
                        return False

                return Tx()

        conf = {"history_retention_days": 30, "alerts_retention_days": 365,
                "audit_retention_days": 365, "api_calls_retention_days": 30}
        got = M.cleanup(Db(), conf)
        self.assertEqual(got, {"sessions": 0, "slave_history": 0, "alerts": 0,
                               "audit_logs": 0, "api_calls": 0})
        self.assertEqual(len(executed), 6)
        self.assertTrue(executed[0].startswith("DELETE FROM sessions"))
        self.assertTrue(executed[-1].startswith("SELECT COUNT(*)"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
