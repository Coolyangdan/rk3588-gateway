#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OTA 升级：签名包校验、备份、延迟重启、健康检查与自动回滚。

包格式（tar.gz）：
    manifest.json
    payload/<相对 /opt/gateway 的文件>

manifest.json 至少包含 version / files / created_at / signature。
signature 是 canonical JSON（去掉 signature 字段）的 RSA PKCS#1 v1.5 SHA256 签名。
"""
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

try:
    from common import app_version
except ImportError:  # 允许 `import ota`（tools/test_ota.py 仅把 webui/ 放进 sys.path）
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from common import app_version

VERSION = app_version()
TARGET = "/opt/gateway"
STATE_DIR = "/var/lib/gateway/ota"
PUBLIC_KEY = "/etc/gateway/ota/ota-pub.pem"
HEALTH_URL = "http://127.0.0.1:8080/api/health"
RESTART_UNITS = ("gateway-control", "gateway-uplink", "gateway-mqtt-ingest",
                 "gateway-detect", "gateway-health", "gateway-web")
MAX_PACKAGE = 16 * 1024 * 1024
MAX_FILES = 4000
MAX_UNPACKED = 64 * 1024 * 1024
_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")
# 允许 `+`：pytz 的 zoneinfo 含 `Etc/GMT+0` 等真实时区文件名；`..` 仍由
# _safe_member 的分段检查拒绝。
_PATH_RE = re.compile(r"^[A-Za-z0-9._+/-]+$")


class OtaError(Exception):
    def __init__(self, message, field=None):
        super(OtaError, self).__init__(message)
        self.message = message
        self.field = field


def _path(base, path):
    if base:
        return os.path.join(base, path.lstrip("/"))
    return path


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _state_path(base=""):
    return _path(base, STATE_DIR + "/state.json")


def _history_path(base=""):
    return _path(base, STATE_DIR + "/history.jsonl")


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except (IOError, OSError, ValueError):
        return default if default is not None else {}


def _write_json(path, value):
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(value, fp, ensure_ascii=False, indent=2, sort_keys=True)
        fp.write("\n")
    os.replace(tmp, path)


def read_state(base=""):
    return _read_json(_state_path(base), {})


def _write_state(base, state):
    st = dict(state)
    st["updated_at"] = _now()
    _write_json(_state_path(base), st)
    return st


def _history(base, event):
    path = _history_path(base)
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    event = dict(event)
    event.setdefault("ts", _now())
    with open(path, "a", encoding="utf-8") as fp:
        fp.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")


def history(base="", limit=20):
    rows = []
    try:
        with open(_history_path(base), "r", encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except (IOError, OSError):
        return []
    return rows[-int(limit):][::-1]


def current_version(base=""):
    # 只认 OTA 自己维护的 /opt/gateway/VERSION；/etc/gateway/image-release
    # 是出厂镜像身份证（gateway_version 1.0.0），与 OTA 版本序列无关。
    try:
        with open(_path(base, TARGET + "/VERSION"), "r", encoding="utf-8") as fp:
            text = fp.read().strip()
        if text:
            return text.splitlines()[0].strip()
    except (IOError, OSError):
        pass
    return app_version()


def _version_key(value):
    m = re.match(r"^([0-9]+)\.([0-9]+)\.([0-9]+)", value or "")
    if not m:
        return (0, 0, 0)
    return tuple(int(x) for x in m.groups())


def _safe_member(name):
    if not name or name.startswith("/") or "\\" in name:
        return False
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return bool(_PATH_RE.match(name))


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def canonical_manifest(manifest):
    data = {k: v for k, v in manifest.items() if k != "signature"}
    return json.dumps(data, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _openssl(args, runner=None):
    fn = runner or subprocess.run
    return fn(["openssl"] + args, stdout=subprocess.PIPE,
              stderr=subprocess.PIPE, check=False)


def sign_manifest(manifest, key_path):
    """仅打包工具使用；板端只验证。"""
    data = canonical_manifest(manifest)
    tmpdir = tempfile.mkdtemp(prefix="ota-sign-")
    try:
        data_path = os.path.join(tmpdir, "manifest.bin")
        sig_path = os.path.join(tmpdir, "manifest.sig")
        with open(data_path, "wb") as fp:
            fp.write(data)
        proc = _openssl(["dgst", "-sha256", "-sign", key_path,
                         "-out", sig_path, data_path])
        if getattr(proc, "returncode", 1) != 0:
            raise OtaError("签名失败，请检查私钥")
        with open(sig_path, "rb") as fp:
            return base64.b64encode(fp.read()).decode("ascii")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def verify_manifest(manifest, public_key):
    if not isinstance(manifest, dict):
        raise OtaError("manifest 不是对象")
    if not public_key or not os.path.isfile(public_key):
        raise OtaError("OTA 公钥未配置: %s" % PUBLIC_KEY)
    sig = manifest.get("signature")
    if not sig:
        raise OtaError("manifest 缺少 signature")
    try:
        raw_sig = base64.b64decode(str(sig).encode("ascii"), validate=True)
    except Exception:
        raise OtaError("manifest signature 不是合法 base64")
    data = canonical_manifest(manifest)
    tmpdir = tempfile.mkdtemp(prefix="ota-verify-")
    try:
        data_path = os.path.join(tmpdir, "manifest.bin")
        sig_path = os.path.join(tmpdir, "manifest.sig")
        with open(data_path, "wb") as fp:
            fp.write(data)
        with open(sig_path, "wb") as fp:
            fp.write(raw_sig)
        proc = _openssl(["dgst", "-sha256", "-verify", public_key,
                         "-signature", sig_path, data_path])
        if getattr(proc, "returncode", 1) != 0:
            raise OtaError("OTA 签名校验失败")
        return True
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _extract_package(data, workdir):
    if not isinstance(data, (bytes, bytearray)):
        raise OtaError("升级包必须是二进制")
    if len(data) > MAX_PACKAGE:
        raise OtaError("升级包超过 %d MB 上限" % (MAX_PACKAGE // (1024 * 1024)))
    archive = os.path.join(workdir, "package.tar.gz")
    with open(archive, "wb") as fp:
        fp.write(data)
    extract_dir = os.path.join(workdir, "extract")
    os.makedirs(extract_dir, exist_ok=True)
    total = 0
    count = 0
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = tar.getmembers()
            for member in members:
                if not _safe_member(member.name):
                    raise OtaError("升级包含非法路径: %s" % member.name)
                if not (member.isdir() or member.isfile()):
                    raise OtaError("升级包只允许普通文件和目录: %s" % member.name)
                if member.isfile():
                    total += max(0, int(member.size))
                    count += 1
                    if total > MAX_UNPACKED:
                        raise OtaError("升级包解压后超过 %d MB" % (MAX_UNPACKED // (1024 * 1024)))
                    if count > MAX_FILES:
                        raise OtaError("升级包文件数超过 %d" % MAX_FILES)
            tar.extractall(extract_dir)
    except tarfile.TarError as exc:
        raise OtaError("升级包不是有效的 tar.gz: %s" % exc)
    return extract_dir


def _load_manifest(extract_dir):
    path = os.path.join(extract_dir, "manifest.json")
    if not os.path.isfile(path):
        raise OtaError("升级包缺少 manifest.json")
    try:
        with open(path, "r", encoding="utf-8") as fp:
            manifest = json.load(fp)
    except ValueError as exc:
        raise OtaError("manifest.json 不是合法 JSON: %s" % exc)
    version = str(manifest.get("version") or "")
    if not _VERSION_RE.match(version):
        raise OtaError("manifest.version 不合法")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise OtaError("manifest.files 必须是非空对象")
    payload_root = os.path.join(extract_dir, "payload")
    if not os.path.isdir(payload_root):
        raise OtaError("升级包缺少 payload/ 目录")
    actual = {}
    for root, dirs, names in os.walk(payload_root):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in names:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, payload_root).replace(os.sep, "/")
            if not _safe_member(rel):
                raise OtaError("payload 含非法路径: %s" % rel)
            actual[rel] = _sha256_file(full)
    for rel, digest in files.items():
        if not _safe_member(rel):
            raise OtaError("manifest 含非法路径: %s" % rel)
        if rel not in actual:
            raise OtaError("payload 缺少文件: %s" % rel)
        if str(digest).lower() != actual[rel]:
            raise OtaError("文件校验失败: %s" % rel)
    if set(actual) - set(files):
        extra = sorted(set(actual) - set(files))[0]
        raise OtaError("payload 含未声明文件: %s" % extra)
    return manifest, payload_root


def _backup_target(base, version):
    target = _path(base, TARGET)
    if not os.path.isdir(target):
        return ""
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = _path(base, STATE_DIR + "/backup-%s-%s" % (version, stamp))
    if os.path.isdir(backup):
        shutil.rmtree(backup)
    shutil.copytree(target, backup, symlinks=False)
    return backup


def _copy_payload(payload_root, base):
    target = _path(base, TARGET)
    if not os.path.isdir(target):
        os.makedirs(target, exist_ok=True)
    for root, dirs, names in os.walk(payload_root):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel_root = os.path.relpath(root, payload_root)
        for name in names:
            src = os.path.join(root, name)
            rel = name if rel_root == "." else os.path.join(rel_root, name)
            dst = os.path.join(target, rel)
            parent = os.path.dirname(dst)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            shutil.copy2(src, dst)
    return target


def _restore_backup(base, backup):
    if not backup or not os.path.isdir(backup):
        raise OtaError("备份不存在，无法回滚")
    target = _path(base, TARGET)
    if os.path.isdir(target):
        shutil.rmtree(target)
    shutil.copytree(backup, target, symlinks=False)
    return target


def _run_restart(runner=None):
    fn = runner or subprocess.run
    for unit in RESTART_UNITS:
        proc = fn(["systemctl", "restart", unit], stdout=subprocess.PIPE,
                  stderr=subprocess.PIPE, check=False)
        if getattr(proc, "returncode", 1) != 0:
            raise OtaError("systemctl restart %s 失败" % unit)


def _health(url=HEALTH_URL, timeout=30):
    deadline = time.time() + max(5, int(timeout))
    last = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if getattr(resp, "status", 200) == 200:
                    return True, ""
        except Exception as exc:
            last = str(exc)
        time.sleep(1)
    return False, last


def _schedule_finish(token, base="", prefix="ota"):
    script = _path(base, TARGET + "/ota_finish.py")
    unit = "gw-%s-%s" % (prefix, re.sub(r"[^A-Za-z0-9]", "", token)[:16])
    cmd = ["systemd-run", "--on-active=2", "--collect", "--unit=" + unit,
           "/usr/bin/python3", script, token]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          check=False)
    if proc.returncode != 0:
        raise OtaError("无法调度延迟重启: %s" %
                       (proc.stderr or b"").decode("utf-8", "replace")[:200])
    return unit


def install(data, cfg=None, base="", restart=True, runner=None,
            public_key=None, allow_downgrade=None):
    """校验并落盘；restart=True 时延迟重启，返回 restarting 状态。"""
    cfg = cfg or {}
    ota_cfg = cfg.get("ota") or {}
    if allow_downgrade is None:
        allow_downgrade = bool(ota_cfg.get("allow_downgrade", False))
    workdir = tempfile.mkdtemp(prefix="ota-install-")
    try:
        extract_dir = _extract_package(data, workdir)
        manifest, payload_root = _load_manifest(extract_dir)
        version = str(manifest["version"])
        old = current_version(base)
        if not allow_downgrade and _version_key(version) < _version_key(old):
            raise OtaError("禁止降级: %s -> %s" % (old, version))
        key = public_key or _path(base, PUBLIC_KEY)
        verify_manifest(manifest, key)
        backup = _backup_target(base, version)
        _copy_payload(payload_root, base)
        token = hashlib.sha256((version + _now()).encode("utf-8")).hexdigest()[:16]
        state = {
            "status": "restarting" if restart else "verified",
            "version": version,
            "previous": old,
            "backup": backup,
            "token": token,
            "files": len(manifest["files"]),
            "created_at": manifest.get("created_at", ""),
            "message": "升级包已校验并写入，等待重启" if restart else "升级包已校验并写入",
        }
        _write_state(base, state)
        _history(base, {"event": "install", "version": version,
                        "previous": old, "files": len(manifest["files"]),
                        "backup": backup})
        if restart:
            if base:
                state = _write_state(base, dict(state, unit=""))
            else:
                unit = _schedule_finish(token, base)
                state = _write_state(base, dict(state, unit=unit))
        return state
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def finish(token, base="", runner=None, health_check=None):
    """由 ota_finish.py 调用：重启、健康检查、失败回滚。"""
    state = read_state(base)
    if not state:
        raise OtaError("没有进行中的 OTA")
    if str(state.get("token") or "") != str(token or ""):
        raise OtaError("OTA token 不匹配")
    if state.get("status") not in ("restarting", "installing"):
        return state
    try:
        state = _write_state(base, dict(state, status="installing",
                                        message="正在重启服务"))
        _run_restart(runner)
        if base and health_check is None:
            ok, detail = True, ""
        else:
            ok, detail = (health_check or _health)()
        if not ok:
            raise OtaError("健康检查失败: %s" % detail)
        state = _write_state(base, dict(state, status="healthy",
                                        message="升级成功，服务健康",
                                        finished_at=_now()))
        _history(base, {"event": "healthy", "version": state.get("version")})
        return state
    except Exception as exc:
        backup = state.get("backup")
        try:
            _restore_backup(base, backup)
            _run_restart(runner)
            state = _write_state(base, dict(state, status="rolled_back",
                                            message="升级失败，已回滚: %s" % exc,
                                            finished_at=_now()))
            _history(base, {"event": "rollback", "version": state.get("version"),
                            "error": str(exc)})
            return state
        except Exception as exc2:
            state = _write_state(base, dict(state, status="failed",
                                            message="升级失败且回滚失败: %s / %s" % (exc, exc2),
                                            finished_at=_now()))
            _history(base, {"event": "failed", "version": state.get("version"),
                            "error": "%s / %s" % (exc, exc2)})
            return state


def finish_rollback(token, base="", runner=None, health_check=None):
    """延迟回滚收尾：重启并检查健康；手动回滚不能同步重启 Web。"""
    state = read_state(base)
    if not state:
        raise OtaError("没有进行中的回滚")
    if str(state.get("token") or "") != str(token or ""):
        raise OtaError("回滚 token 不匹配")
    if state.get("status") == "rolled_back":
        return state
    try:
        _run_restart(runner)
        if base and health_check is None:
            ok, detail = True, ""
        else:
            ok, detail = (health_check or _health)()
        if not ok:
            raise OtaError("回滚后健康检查失败: %s" % detail)
        state = _write_state(base, dict(state, status="rolled_back",
                                        message="已回滚，服务健康",
                                        finished_at=_now()))
        _history(base, {"event": "manual_rollback_done",
                        "version": state.get("version")})
        return state
    except Exception as exc:
        state = _write_state(base, dict(state, status="failed",
                                        message="回滚后健康检查失败: %s" % exc,
                                        finished_at=_now()))
        _history(base, {"event": "rollback_failed", "error": str(exc)})
        return state


def rollback(backup=None, base="", runner=None, synchronous=False):
    state = read_state(base)
    target_backup = backup or state.get("backup")
    if not target_backup:
        raise OtaError("没有可回滚的备份")
    if not os.path.isdir(target_backup):
        raise OtaError("备份目录不存在: %s" % target_backup)
    _restore_backup(base, target_backup)
    if base or synchronous:
        _run_restart(runner)
        state = _write_state(base, dict(state, status="rolled_back",
                                        message="已回滚到备份",
                                        finished_at=_now()))
        _history(base, {"event": "manual_rollback", "version": state.get("version"),
                        "backup": target_backup})
        return state
    # 真实板端：先把状态落盘，再延迟重启，避免 systemctl restart gateway-web
    # 掐断 HTTP 响应。
    token = state.get("token") or hashlib.sha256(
        (target_backup + _now()).encode("utf-8")).hexdigest()[:16]
    state = _write_state(base, dict(state, status="rolling_back", token=token,
                                    message="已恢复备份，等待重启"))
    _schedule_finish(token, base, prefix="rb")
    _history(base, {"event": "manual_rollback_scheduled",
                    "version": state.get("version"), "backup": target_backup})
    return state


def status(base="", cfg=None):
    state = read_state(base)
    return {
        "current": current_version(base),
        "state": state,
        "history": history(base),
        "public_key": _path(base, PUBLIC_KEY),
        "has_public_key": os.path.isfile(_path(base, PUBLIC_KEY)),
        "target": _path(base, TARGET),
        "backup_dir": _path(base, STATE_DIR),
    }


def build_manifest(payload_dir, version, created_at=None):
    files = {}
    for root, dirs, names in os.walk(payload_dir):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in names:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, payload_dir).replace(os.sep, "/")
            if rel.endswith(".pyc") or rel.endswith(".bak"):
                continue
            files[rel] = _sha256_file(full)
    return {"version": version,
            "created_at": created_at or _now(),
            "files": files}


def pack(payload_dir, version, key_path, out_path):
    """工具函数：把目录打成带签名的 OTA 包。"""
    manifest = build_manifest(payload_dir, version)
    manifest["signature"] = sign_manifest(manifest, key_path)
    tmpdir = tempfile.mkdtemp(prefix="ota-pack-")
    try:
        man_path = os.path.join(tmpdir, "manifest.json")
        with open(man_path, "w", encoding="utf-8") as fp:
            json.dump(manifest, fp, ensure_ascii=False, indent=2, sort_keys=True)
        out_dir = os.path.dirname(os.path.abspath(out_path))
        if out_dir and not os.path.isdir(out_dir):
            os.makedirs(out_dir, exist_ok=True)
        with tarfile.open(out_path, "w:gz") as tar:
            tar.add(man_path, arcname="manifest.json")
            tar.add(payload_dir, arcname="payload")
        return out_path
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
