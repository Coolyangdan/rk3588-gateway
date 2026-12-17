#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""log_rotate 单元测试。"""
import glob
import gzip
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "project", "gateway"))

import log_rotate as L  # noqa: E402


class LogRotateTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="gw-log-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_small_file_untouched(self):
        path = os.path.join(self.dir, "gateway.log")
        with open(path, "w") as f:
            f.write("small\n")
        got = L.rotate_file(path, max_bytes=1024)
        self.assertFalse(got["rotated"])
        self.assertEqual(os.path.getsize(path), 7)

    def test_large_file_rotated_and_truncated(self):
        path = os.path.join(self.dir, "gateway.log")
        with open(path, "w") as f:
            f.write("x" * 2048 + "\n")
        got = L.rotate_file(path, now=1700000000, max_bytes=1024, keep=2)
        self.assertTrue(got["rotated"])
        self.assertEqual(os.path.getsize(path), 0)
        self.assertTrue(os.path.isfile(got["archive"]))
        with gzip.open(got["archive"], "rt") as f:
            self.assertEqual(len(f.read()), 2049)

    def test_keeps_only_recent_archives(self):
        path = os.path.join(self.dir, "gateway.log")
        for i in range(4):
            with open(path, "w") as f:
                f.write("%d" % i + "y" * 2048)
            L.rotate_file(path, now=1700000000 + i, max_bytes=1024, keep=2)
        archives = sorted(glob.glob(path + ".*.gz"))
        self.assertEqual(len(archives), 2)
        with gzip.open(archives[-1], "rt") as f:
            self.assertTrue(f.read().startswith("3"))

    def test_run_ignores_other_files(self):
        with open(os.path.join(self.dir, "gateway.log"), "w") as f:
            f.write("z" * 2048)
        with open(os.path.join(self.dir, "notes.txt"), "w") as f:
            f.write("z" * 2048)
        got = L.run(self.dir, max_bytes=1024)
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["rotated"])
        self.assertEqual(len(glob.glob(os.path.join(self.dir, "*.gz"))), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
