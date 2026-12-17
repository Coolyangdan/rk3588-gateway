#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网关文本日志轮转（板端没有 logrotate，用自带 timer 每日执行）。

只处理 /var/log/gateway/*.log：超过 max_bytes 才轮转，gzip 保留最近 keep 份，
原文件用 truncate 保留 inode，避免正在写日志的进程继续写旧 fd。
"""
import glob
import gzip
import os
import shutil
import sys
import time

LOG_DIR = os.environ.get("GATEWAY_LOG_DIR") or "/var/log/gateway"
MAX_BYTES = 10 * 1024 * 1024
KEEP = 7


def rotate_file(path, now=None, max_bytes=MAX_BYTES, keep=KEEP):
    """轮转单个文件；未达阈值返回 rotated=False。"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return {"file": path, "rotated": False, "reason": "missing"}
    if size < int(max_bytes):
        return {"file": path, "rotated": False, "bytes": size}
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now or time.time()))
    target = "%s.%s.gz" % (path, stamp)
    try:
        with open(path, "rb") as src, gzip.open(target, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        # copytruncate：保留原 inode，写日志的进程不需要重开文件
        with open(path, "wb"):
            pass
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    except OSError as exc:
        return {"file": path, "rotated": False, "error": str(exc)}
    rotated = sorted(glob.glob(path + ".*.gz"))
    for old in rotated[:-int(keep)]:
        try:
            os.remove(old)
        except OSError:
            pass
    return {"file": path, "rotated": True, "bytes": size,
            "archive": target, "kept": min(len(rotated), int(keep))}


def run(log_dir=None, now=None, max_bytes=MAX_BYTES, keep=KEEP):
    root = log_dir or LOG_DIR
    out = []
    if not os.path.isdir(root):
        return out
    for path in sorted(glob.glob(os.path.join(root, "*.log"))):
        out.append(rotate_file(path, now=now, max_bytes=max_bytes, keep=keep))
    return out


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    root = argv[0] if argv else LOG_DIR
    result = run(root)
    changed = [x for x in result if x.get("rotated")]
    for item in result:
        if item.get("rotated"):
            print("[logrotate] %s -> %s" % (item["file"], item["archive"]))
        elif item.get("error"):
            print("[logrotate] %s ERROR %s" % (item["file"], item["error"]))
    print("LOG_ROTATE_OK files=%d rotated=%d" % (len(result), len(changed)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
