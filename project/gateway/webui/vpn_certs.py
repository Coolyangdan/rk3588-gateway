#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VPN 证书文件管理: 状态、上传、板端生成。

安全约束:
  - 私钥内容不返回给前端, 只返回是否存在/权限/指纹;
  - 写入前用 openssl 校验, 私钥 0600, 证书 0644;
  - 覆盖前备份旧文件。
"""
import os
import re
import shutil
import subprocess
import tempfile
import time

CERT_DIR = "/etc/swanctl"
MAX_PEM = 64 * 1024
FILES = {
    "local": ("x509", "gateway.pem", 0o644),
    "key": ("private", "gateway.key", 0o600),
    "ca": ("x509ca", "ca.pem", 0o644),
}
GEN_SCRIPT = "/opt/gateway/ipsec/gen-certs.sh"


class VpnCertError(ValueError):
    def __init__(self, message, field=""):
        ValueError.__init__(self, message)
        self.message = message
        self.field = field


def _root():
    return os.environ.get("VPN_CERT_DIR") or CERT_DIR


def _path(kind):
    if kind not in FILES:
        raise VpnCertError("证书类型必须是 local/key/ca", "kind")
    sub, name, _ = FILES[kind]
    return os.path.join(_root(), sub, name)


def _openssl(args, input_bytes=None, runner=None):
    run = runner or subprocess.run
    try:
        return run(["openssl"] + args, input=input_bytes, capture_output=True,
                   text=False, timeout=15)
    except FileNotFoundError:
        raise VpnCertError("板上缺少 openssl，无法校验证书", "cert")
    except subprocess.TimeoutExpired:
        raise VpnCertError("openssl 校验超时", "cert")


def _pem_text(pem):
    if not isinstance(pem, str) or "BEGIN " not in pem:
        raise VpnCertError("请粘贴 PEM 格式证书/私钥", "pem")
    raw = pem.encode("utf-8")
    if len(raw) > MAX_PEM:
        raise VpnCertError("PEM 文件不能超过 64KB", "pem")
    return raw


def _validate(kind, raw, runner=None):
    suffix = ".key" if kind == "key" else ".pem"
    fd, tmp = tempfile.mkstemp(prefix="vpn-cert-", suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        if kind == "key":
            text = raw.decode("utf-8", "replace")
            if "ENCRYPTED" in text:
                raise VpnCertError("不支持带口令的私钥，请先解密成 PEM", "pem")
            proc = _openssl(["pkey", "-in", tmp, "-noout", "-check"], runner=runner)
            out = (proc.stdout or b"") + (proc.stderr or b"")
            if proc.returncode != 0:
                raise VpnCertError("私钥格式无效: %s" % out.decode("utf-8", "replace")[:200], "pem")
        else:
            proc = _openssl(["x509", "-in", tmp, "-noout"], runner=runner)
            out = (proc.stdout or b"") + (proc.stderr or b"")
            if proc.returncode != 0:
                raise VpnCertError("证书格式无效: %s" % out.decode("utf-8", "replace")[:200], "pem")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def save_pem(kind, pem, runner=None):
    """校验并保存一张 PEM；返回最新状态。"""
    raw = _pem_text(pem)
    _validate(kind, raw, runner=runner)
    path = _path(kind)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.isfile(path):
        backup = path + ".bak." + time.strftime("%Y%m%d%H%M%S")
        shutil.copy2(path, backup)
    tmp = path + ".tmp." + os.urandom(3).hex()
    try:
        with open(tmp, "wb") as f:
            f.write(raw)
        os.chmod(tmp, FILES[kind][2])
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    if kind == "key":
        os.chmod(path, 0o600)
    return status(runner=runner)


def _cert_info(path, runner=None):
    if not os.path.isfile(path) or os.path.getsize(path) <= 0:
        return {"present": False}
    info = {"present": True}
    proc = _openssl(["x509", "-in", path, "-noout", "-subject", "-enddate", "-fingerprint", "-sha256"],
                    runner=runner)
    if proc.returncode == 0:
        text = (proc.stdout or b"").decode("utf-8", "replace")
        for line in text.splitlines():
            if "subject=" in line:
                info["subject"] = line.split("subject=", 1)[1].strip()
            elif "notAfter=" in line:
                info["not_after"] = line.split("notAfter=", 1)[1].strip()
            elif "Fingerprint=" in line:
                info["fingerprint"] = line.split("Fingerprint=", 1)[1].strip()
    else:
        info["error"] = "证书无法解析"
    return info


def status(runner=None):
    root = _root()
    local = _cert_info(os.path.join(root, "x509", "gateway.pem"), runner=runner)
    key_path = os.path.join(root, "private", "gateway.key")
    key = {"present": os.path.isfile(key_path) and os.path.getsize(key_path) > 0}
    if key["present"]:
        key["mode"] = oct(os.stat(key_path).st_mode & 0o777)
    ca = _cert_info(os.path.join(root, "x509ca", "ca.pem"), runner=runner)
    return {"local": local, "key": key, "ca": ca, "dir": root}


def generate(force=False, local_id=None, days=3650, script=None, runner=None):
    """调用板端 gen-certs.sh；默认不覆盖已有 CA。"""
    script = script or os.environ.get("GATEWAY_GEN_CERTS") or GEN_SCRIPT
    if not os.path.exists(script):
        raise VpnCertError("生成脚本不存在: %s" % script, "cert")
    env = os.environ.copy()
    env.update({"CERT_DIR": _root(), "FORCE": "1" if force else "0", "DAYS": str(days)})
    if local_id:
        if not re.fullmatch(r"[A-Za-z0-9@._:+-]{1,64}", str(local_id)):
            raise VpnCertError("本端 ID 不能用于证书 CN", "vpn.local_id")
        env["SRV_CN"] = str(local_id)
        env["SRV_DNS"] = str(local_id) if "." in str(local_id) else "gateway.local"
    run = runner or subprocess.run
    proc = run(["/bin/bash", script], env=env, capture_output=True, text=True, timeout=90)
    out = ""
    for part in (proc.stdout, proc.stderr):
        if part:
            out += part.decode("utf-8", "replace") if isinstance(part, bytes) else part
    out = out[-4000:]
    try:
        st = status(runner=runner)
    except VpnCertError as exc:
        st = {"error": exc.message}
    return {"ok": proc.returncode == 0, "output": out, "cert": st}
