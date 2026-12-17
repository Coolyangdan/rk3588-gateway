#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ota 单元测试：临时目录 + openssl，不碰宿主 /opt 与 systemd。"""
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway", "webui"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import ota  # noqa: E402
import ota_pack  # noqa: E402

checks = []


def check(name, ok, detail=""):
    checks.append((name, bool(ok), detail))


class Result(object):
    def __init__(self, code=0, out="", err=""):
        self.returncode = code
        self.stdout = out
        self.stderr = err


class FakeRunner(object):
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        return Result(0)


def gen_keys(tmp):
    key = os.path.join(tmp, "key.pem")
    pub = os.path.join(tmp, "pub.pem")
    subprocess.run(["openssl", "genrsa", "-out", key, "2048"],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["openssl", "rsa", "-in", key, "-pubout", "-out", pub],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return key, pub


def make_payload(tmp, version="0.4.0"):
    src = os.path.join(tmp, "src")
    os.makedirs(os.path.join(src, "webui"))
    with open(os.path.join(src, "VERSION"), "w", encoding="utf-8") as f:
        f.write(version + "\n")
    with open(os.path.join(src, "app.py"), "w", encoding="utf-8") as f:
        f.write("# new app\n")
    with open(os.path.join(src, "webui", "x.py"), "w", encoding="utf-8") as f:
        f.write("x = 1\n")
    return src


def make_base(tmp, version="0.3.0", name="root"):
    base = os.path.join(tmp, name)
    target = os.path.join(base, "opt", "gateway")
    os.makedirs(target)
    with open(os.path.join(target, "VERSION"), "w", encoding="utf-8") as f:
        f.write(version + "\n")
    with open(os.path.join(target, "app.py"), "w", encoding="utf-8") as f:
        f.write("# old app\n")
    return base


def main():
    tmp = tempfile.mkdtemp(prefix="ota-test-")
    try:
        key, pub = gen_keys(tmp)
        src = make_payload(tmp)
        package = os.path.join(tmp, "gateway-0.4.0.tar.gz")
        ota.pack(src, "0.4.0", key, package)
        data = open(package, "rb").read()
        check("pack.exists", os.path.getsize(package) > 0)

        # 正常安装
        base = make_base(tmp)
        os.makedirs(os.path.join(base, "etc", "gateway", "ota"))
        shutil.copy2(pub, os.path.join(base, "etc", "gateway", "ota", "ota-pub.pem"))
        state = ota.install(data, base=base, restart=False)
        check("install.state", state.get("status") == "verified")
        check("install.version", ota.current_version(base) == "0.4.0")
        check("install.file", open(os.path.join(base, "opt", "gateway", "webui", "x.py"),
                                   encoding="utf-8").read() == "x = 1\n")
        check("install.backup", bool(state.get("backup")) and os.path.isdir(state["backup"]))
        check("install.history", len(ota.history(base)) >= 1)

        # 健康检查成功
        state = ota.install(data, base=base, restart=True)
        run = FakeRunner()
        out = ota.finish(state["token"], base=base, runner=run,
                         health_check=lambda: (True, ""))
        check("finish.healthy", out.get("status") == "healthy")
        check("finish.restarted", len(run.calls) >= 3)

        # 健康检查失败 -> 回滚
        base2 = make_base(tmp, "0.3.0", "root2")
        os.makedirs(os.path.join(base2, "etc", "gateway", "ota"))
        shutil.copy2(pub, os.path.join(base2, "etc", "gateway", "ota", "ota-pub.pem"))
        state2 = ota.install(data, base=base2, restart=True)
        out2 = ota.finish(state2["token"], base=base2, runner=FakeRunner(),
                          health_check=lambda: (False, "boom"))
        check("finish.rollback_state", out2.get("status") == "rolled_back")
        check("finish.rollback_file", open(os.path.join(base2, "opt", "gateway", "app.py"),
                                           encoding="utf-8").read() == "# old app\n")

        # 手动回滚
        base3 = make_base(tmp, "0.3.0", "root3")
        os.makedirs(os.path.join(base3, "etc", "gateway", "ota"))
        shutil.copy2(pub, os.path.join(base3, "etc", "gateway", "ota", "ota-pub.pem"))
        ota.install(data, base=base3, restart=False)
        ota.rollback(base=base3, runner=FakeRunner())
        check("rollback.version", ota.current_version(base3) == "0.3.0")

        # 禁降级
        base4 = make_base(tmp, "0.5.0", "root4")
        os.makedirs(os.path.join(base4, "etc", "gateway", "ota"))
        shutil.copy2(pub, os.path.join(base4, "etc", "gateway", "ota", "ota-pub.pem"))
        try:
            ota.install(data, base=base4, restart=False)
            check("install.downgrade_rejected", False)
        except ota.OtaError as exc:
            check("install.downgrade_rejected", "禁止降级" in exc.message)

        # 签名错误
        import json
        manifest = ota.build_manifest(src, "0.4.0")
        manifest["signature"] = "AAAA"
        try:
            ota.verify_manifest(manifest, pub)
            check("verify.bad_signature", False)
        except ota.OtaError as exc:
            check("verify.bad_signature", "签名校验失败" in exc.message)

        # 未配置公钥
        base5 = make_base(tmp, "0.3.0", "root5")
        try:
            ota.install(data, base=base5, restart=False)
            check("install.no_key", False)
        except ota.OtaError as exc:
            check("install.no_key", "公钥未配置" in exc.message)

        # 路径穿越
        bad = os.path.join(tmp, "bad.tar.gz")
        bad_dir = os.path.join(tmp, "bad")
        os.makedirs(bad_dir)
        with open(os.path.join(bad_dir, "evil"), "w", encoding="utf-8") as f:
            f.write("x")
        with tarfile.open(bad, "w:gz") as tar:
            tar.add(os.path.join(bad_dir, "evil"), arcname="../evil")
        try:
            ota.install(open(bad, "rb").read(), base=base, restart=False)
            check("install.path_traversal", False)
        except ota.OtaError as exc:
            check("install.path_traversal", "非法路径" in exc.message)

        # OTA 携带 vendor：按 wheels.txt 解包 wheel 进 payload/vendor 后安装
        wheels_dir = os.path.join(tmp, "wheels")
        os.makedirs(wheels_dir)
        whl = os.path.join(wheels_dir, "dummy_pkg-1.0-py3-none-any.whl")
        with zipfile.ZipFile(whl, "w") as zf:
            zf.writestr("dummy_pkg/__init__.py", "VALUE = 1\n")
            zf.writestr("dummy_pkg/zone+1.txt", "ZONE = 1\n")
            zf.writestr("dummy_pkg-1.0.dist-info/METADATA",
                        "Metadata-Version: 2.1\nName: dummy-pkg\nVersion: 1.0\n")
        vtmp = os.path.join(tmp, "vsrcroot")
        os.makedirs(vtmp)
        vsrc = make_payload(vtmp, "0.4.0")
        os.makedirs(os.path.join(vsrc, "image"))
        with open(os.path.join(vsrc, "image", "manifest.json"), "w", encoding="utf-8") as f:
            f.write('{"vendor_packages": ["dummy_pkg"]}\n')
        wheels_file = os.path.join(vsrc, "image", "wheels.txt")
        with open(wheels_file, "w", encoding="utf-8") as f:
            f.write("dummy_pkg-1.0-py3-none-any.whl dummy\n")
        vpayload = os.path.join(tmp, "vpayload")
        ota_pack._copy_payload(vsrc, vpayload)
        nwheels, nfiles = ota_pack._unpack_vendor(vpayload, wheels_file, wheels_dir)
        check("vendor.unpack", nwheels == 1 and nfiles == 3 and
              os.path.isfile(os.path.join(vpayload, "vendor", "dummy_pkg", "__init__.py")))
        vpackage = os.path.join(tmp, "gateway-0.4.0-vendor.tar.gz")
        ota.pack(vpayload, "0.4.0", key, vpackage)
        with tarfile.open(vpackage, "r:gz") as tf:
            names = tf.getnames()
        check("vendor.packaged", "payload/vendor/dummy_pkg/__init__.py" in names and
              "payload/VERSION" in names)
        vbase = make_base(tmp, "0.3.0", "root6")
        os.makedirs(os.path.join(vbase, "etc", "gateway", "ota"))
        shutil.copy2(pub, os.path.join(vbase, "etc", "gateway", "ota", "ota-pub.pem"))
        ota.install(open(vpackage, "rb").read(), base=vbase, restart=False)
        vfile = os.path.join(vbase, "opt", "gateway", "vendor", "dummy_pkg", "__init__.py")
        check("vendor.install", os.path.isfile(vfile) and
              open(vfile, encoding="utf-8").read() == "VALUE = 1\n")
        check("vendor.plus_path.install",
              ota._safe_member("vendor/dummy_pkg/zone+1.txt") and
              os.path.isfile(os.path.join(vbase, "opt", "gateway", "vendor",
                                          "dummy_pkg", "zone+1.txt")))
        try:
            ota_pack._resolve_wheels(os.path.join(vsrc, "image", "wheels.txt"),
                                     os.path.join(tmp, "no-such-wheels"))
            check("vendor.missing_wheel", False)
        except SystemExit:
            check("vendor.missing_wheel", True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [c for c in checks if not c[1]]
    for name, ok, detail in checks:
        print("%s %s%s" % ("PASS" if ok else "FAIL", name,
                           (" :: " + detail) if detail and not ok else ""))
    print("total=%d passed=%d failed=%d" % (len(checks), len(checks) - len(failed), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
