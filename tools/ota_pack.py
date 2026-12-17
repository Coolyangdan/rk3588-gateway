#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成带签名的 OTA 包。

用法：
  python tools/ota_pack.py --source project/gateway --version 0.4.0 \
      --key .plan-mode/ota/ota-key.pem --out .plan-mode/ota/gateway-0.4.0.tar.gz
  python tools/ota_pack.py ... --generate-key .plan-mode/ota
"""
import argparse
import fnmatch
import os
import re
import shutil
import subprocess
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "project", "gateway", "webui"))

import ota  # noqa: E402

SKIP_NAMES = {"config.yaml", "config.yaml.bak", "__pycache__", "node_modules",
              ".tmp-ing", "dist", ".security", ".git", "bake.env"}
SKIP_SUFFIX = (".pyc", ".pyo", ".bak", ".log", ".swp", ".key", ".img")
CP_TAG_RE = re.compile(r"cp3[0-9]+")


def _resolve_wheels(wheels_file, wheels_dir, cpver="cp310"):
    """按 wheels.txt 选出要解包的 wheel；返回 [(文件名, 绝对路径), ...]。"""
    if not os.path.isfile(wheels_file):
        raise SystemExit("wheels 清单不存在: %s" % wheels_file)
    if not os.path.isdir(wheels_dir):
        raise SystemExit("wheel 目录不存在: %s" % wheels_dir)
    selected = []
    seen = set()
    with open(wheels_file, "r", encoding="utf-8") as fp:
        for raw in fp:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            token = line.split()[0]
            if any(ch in token for ch in "*?["):
                pattern = CP_TAG_RE.sub(cpver, token) if "*" in token else token
                names = sorted(n for n in os.listdir(wheels_dir)
                               if fnmatch.fnmatch(n, pattern)
                               and os.path.isfile(os.path.join(wheels_dir, n)))
            else:
                names = [token] if os.path.isfile(os.path.join(wheels_dir, token)) else []
            if not names:
                raise SystemExit("wheel 没找到: %s (目录 %s)" % (token, wheels_dir))
            if len(names) > 1:
                raise SystemExit("wheel 匹配到多个文件: %s -> %s" %
                                 (token, ", ".join(names)))
            if names[0] in seen:
                continue
            seen.add(names[0])
            selected.append((names[0], os.path.join(wheels_dir, names[0])))
    if not selected:
        raise SystemExit("wheels 清单为空: %s" % wheels_file)
    return selected


def _extract_wheel(whl, vendor_dir):
    """安全解包 wheel 到 vendor（跳过缓存与编译产物）。"""
    count = 0
    with zipfile.ZipFile(whl, "r") as zf:
        for info in zf.infolist():
            name = info.filename
            if name.endswith("/"):
                continue
            if name.startswith("/") or "\\" in name:
                raise SystemExit("wheel 含非法路径: %s" % name)
            parts = name.split("/")
            if any(p in ("", ".", "..") for p in parts):
                raise SystemExit("wheel 含非法路径: %s" % name)
            if "__pycache__" in parts or name.endswith((".pyc", ".pyo")):
                continue
            dst = os.path.join(vendor_dir, *parts)
            parent = os.path.dirname(dst)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            with zf.open(info, "r") as src, open(dst, "wb") as out:
                shutil.copyfileobj(src, out)
            count += 1
    return count


def _unpack_vendor(payload, wheels_file, wheels_dir):
    vendor = os.path.join(payload, "vendor")
    if not os.path.isdir(vendor):
        os.makedirs(vendor, exist_ok=True)
    selected = _resolve_wheels(wheels_file, wheels_dir)
    total = 0
    names = []
    for wheel, path in selected:
        total += _extract_wheel(path, vendor)
        names.append(wheel)
    manifest_path = os.path.join(payload, "image", "manifest.json")
    if os.path.isfile(manifest_path):
        import json
        with open(manifest_path, "r", encoding="utf-8") as fp:
            manifest = json.load(fp)
        for pkg in manifest.get("vendor_packages") or []:
            if not os.path.exists(os.path.join(vendor, pkg)):
                raise SystemExit("vendor 缺少 manifest 声明的包: %s" % pkg)
    return len(selected), total


def _generate_keys(dir_path):
    if not os.path.isdir(dir_path):
        os.makedirs(dir_path, exist_ok=True)
    key = os.path.join(dir_path, "ota-key.pem")
    pub = os.path.join(dir_path, "ota-pub.pem")
    subprocess.run(["openssl", "genrsa", "-out", key, "2048"], check=True)
    subprocess.run(["openssl", "rsa", "-in", key, "-pubout", "-out", pub],
                   check=True)
    return key, pub


def _copy_payload(source, target):
    if not os.path.isdir(target):
        os.makedirs(target, exist_ok=True)
    for root, dirs, names in os.walk(source):
        dirs[:] = [d for d in dirs if d not in SKIP_NAMES]
        rel_root = os.path.relpath(root, source)
        for name in names:
            if name in SKIP_NAMES or name.endswith(SKIP_SUFFIX):
                continue
            src = os.path.join(root, name)
            rel = name if rel_root == "." else os.path.join(rel_root, name)
            dst = os.path.join(target, rel)
            parent = os.path.dirname(dst)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            with open(src, "rb") as fp_in, open(dst, "wb") as fp_out:
                fp_out.write(fp_in.read())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default=os.path.join(ROOT, "project", "gateway"))
    parser.add_argument("--version", required=True)
    parser.add_argument("--key", default="")
    parser.add_argument("--generate-key", default="")
    parser.add_argument("--out", required=True)
    parser.add_argument("--wheels-dir", default=os.path.join(ROOT, "tools", "rknn3_lite_whl"))
    parser.add_argument("--wheels-file", default="")
    parser.add_argument("--no-vendor", action="store_true",
                        help="不把 wheels.txt 的依赖解包进 payload/vendor（仅旧式代码包）")
    args = parser.parse_args()

    key = args.key
    if args.generate_key:
        key, pub = _generate_keys(args.generate_key)
        print("KEY %s" % key)
        print("PUB %s" % pub)
    if not key or not os.path.isfile(key):
        parser.error("--key 不存在；可加 --generate-key <dir> 生成密钥")

    import tempfile
    work = tempfile.mkdtemp(prefix="ota-pack-src-")
    try:
        payload = os.path.join(work, "payload")
        _copy_payload(args.source, payload)
        vendor_info = None
        if not args.no_vendor:
            wheels_file = args.wheels_file or os.path.join(args.source, "image", "wheels.txt")
            vendor_info = _unpack_vendor(payload, wheels_file, args.wheels_dir)
        with open(os.path.join(payload, "VERSION"), "w", encoding="utf-8") as fp:
            fp.write(args.version.strip() + "\n")
        out = os.path.abspath(args.out)
        ota.pack(payload, args.version, key, out)
        if vendor_info is not None:
            print("VENDOR_OK wheels=%d files=%d" % vendor_info)
        print("PACK_OK %s bytes=%d version=%s" % (out, os.path.getsize(out), args.version))
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
