#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MySQL 业务库维护: 清理 / 备份 / 体检。

    python3 /opt/gateway/maintenance.py cleanup    # 过期会话 + 保留期清理
    python3 /opt/gateway/maintenance.py backup     # mysqldump -> /etc/gateway/backups
    python3 /opt/gateway/maintenance.py health     # 表行数与连接自检

由 gateway-db-maintenance.timer(每日 03:17) 与 gateway-db-backup.timer(每日 02:47) 调用。
失败返回非 0，unit 里 Restart=no，日志在 journalctl。
"""
import glob
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

sys.path.insert(0, "/opt/gateway")
sys.path.insert(0, "/opt/gateway/vendor")

from common import load_config, BACKUP_DIR  # noqa: E402
from db import get_database, load_db_config, read_env_file  # noqa: E402

KEEP_BACKUPS = 14
BUNDLE_KEEP = 7
HISTORY_ROW_CAP = 5_000_000
BUNDLE_FORMAT = "gateway-backup/1"
BUNDLE_FILES = (
    "etc/gateway/config.yaml",
    "var/lib/gateway/state.json",
    "var/lib/gateway/health-state.json",
    "var/lib/gateway/ota/state.json",
    "var/lib/gateway/ota/history.json",
)
BUNDLE_GLOBS = ("etc/gateway/tls/*.crt",)


def log(msg):
    print("[maint] %s" % msg, flush=True)


def cleanup(db, conf):
    """删除过期会话与超过保留期的业务行。返回各表删除行数。"""
    now = time.time()
    deleted = {}
    with db.transaction() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM sessions WHERE expires_at < FROM_UNIXTIME(%s)",
                        (int(now),))
            deleted["sessions"] = cur.rowcount

            for table, days in (("slave_history", conf["history_retention_days"]),
                                ("alerts", conf["alerts_retention_days"]),
                                ("audit_logs", conf["audit_retention_days"]),
                                ("api_calls", conf["api_calls_retention_days"])):
                cur.execute(
                    "DELETE FROM %s WHERE ts < NOW() - INTERVAL %%s DAY" % table,
                    (int(days),))
                deleted[table] = cur.rowcount

            # 历史行数上限：超了删最老的一批，避免 `事件风暴` 撑爆磁盘
            cur.execute("SELECT COUNT(*) AS n FROM slave_history")
            rows = int(cur.fetchone()["n"])
            if rows > HISTORY_ROW_CAP:
                extra = rows - HISTORY_ROW_CAP
                cur.execute(
                    "DELETE FROM slave_history ORDER BY ts ASC LIMIT %s", (extra,))
                deleted["slave_history_cap"] = cur.rowcount

    log("cleanup %s" % ", ".join("%s=%d" % kv for kv in deleted.items()))
    return deleted


def backup(db, conf):
    """mysqldump 到 BACKUP_DIR/db-YYYYmmdd-HHMMSS.sql.gz，保留最近 14 份。"""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    os.chmod(BACKUP_DIR, 0o700)
    path = os.path.join(BACKUP_DIR, "db-%s.sql.gz" % time.strftime("%Y%m%d-%H%M%S"))
    env = dict(os.environ)
    env["MYSQL_PWD"] = conf["password"]
    cmd = ("mysqldump --single-transaction --quick --default-character-set=utf8mb4 "
           "-h %s -P %d -u %s %s | gzip -9 > %s"
           % (conf["host"], conf["port"], conf["user"], conf["name"], path))
    t0 = time.time()
    rc = subprocess.call(cmd, shell=True, env=env)
    if rc != 0:
        log("backup FAIL rc=%d" % rc)
        return rc
    os.chmod(path, 0o600)
    log("backup ok %s (%.1fs, %.1f MB)"
        % (path, time.time() - t0, os.path.getsize(path) / 1048576.0))

    backups = sorted(
        os.path.join(BACKUP_DIR, f) for f in os.listdir(BACKUP_DIR)
        if f.startswith("db-") and f.endswith(".sql.gz"))
    for old in backups[:-KEEP_BACKUPS]:
        try:
            os.remove(old)
            log("prune %s" % old)
        except OSError as exc:
            log("prune 失败 %s: %s" % (old, exc))
    return 0


def _root(base, relative):
    # base="" 表示板端绝对根；不能返回相对路径，否则 systemd 的 cwd 会改变备份源
    return os.path.join(base or "/", relative.lstrip("/"))


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _version(base=""):
    path = _root(base, "/opt/gateway/VERSION")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip().splitlines()[0]
    except (OSError, IndexError):
        return ""


def _dump_db(conf, path):
    """mysqldump --databases -> gzip；失败抛 RuntimeError，由调用方决定是否中止备份。"""
    if not shutil.which("mysqldump"):
        raise RuntimeError("缺少 mysqldump，无法做含数据库的全量备份")
    env = dict(os.environ, MYSQL_PWD=conf.get("password") or "")
    cmd = ["mysqldump", "--single-transaction", "--quick", "--no-tablespaces",
           "--default-character-set=utf8mb4", "-h", str(conf.get("host")),
           "-P", str(conf.get("port")), "-u", str(conf.get("user")),
           "--databases", str(conf.get("name"))]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=env)
    try:
        with gzip.open(path, "wb", compresslevel=6) as gz:
            shutil.copyfileobj(proc.stdout, gz, 1024 * 1024)
    finally:
        if proc.stdout:
            proc.stdout.close()
        err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace")
        if proc.stderr:
            proc.stderr.close()
        rc = proc.wait()
    if rc != 0:
        raise RuntimeError("mysqldump 失败: %s" % (err.strip()[:300] or ("rc=%d" % rc)))


def bundle(cfg=None, conf=None, base="", out_dir=None, include_db=True, dump_db=None):
    """生成含 config/state/公开证书/MySQL 的全量备份；返回文件与清单摘要。

    base 仅用于测试/临时根；默认按绝对路径读取板端文件。
    """
    cfg = cfg if cfg is not None else load_config()
    conf = conf if conf is not None else load_db_config(cfg)
    target_dir = out_dir or (_root(base, BACKUP_DIR) if base else BACKUP_DIR)
    os.makedirs(target_dir, mode=0o700, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = os.path.join(target_dir, "bundle-%s.tar.gz" % stamp)
    with tempfile.TemporaryDirectory(prefix="gw-backup-") as tmp:
        files = []
        for rel in BUNDLE_FILES:
            src = _root(base, rel)
            if os.path.isfile(src):
                files.append((rel, src))
        for pattern in BUNDLE_GLOBS:
            for src in sorted(glob.glob(_root(base, pattern))):
                if os.path.isfile(src):
                    files.append((os.path.relpath(src, base or "/").replace(os.sep, "/"),
                                  src))
        database = False
        db_path = os.path.join(tmp, "db", "gateway.sql.gz")
        if include_db and conf.get("enabled"):
            os.makedirs(os.path.dirname(db_path), exist_ok=True)
            (dump_db or _dump_db)(conf, db_path)
            files.append(("db/gateway.sql.gz", db_path))
            database = True
        manifest = {
            "format": BUNDLE_FORMAT,
            "version": _version(base),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "database": database,
            "private_keys": False,
            "files": {rel: _sha256(src) for rel, src in files},
        }
        manifest_path = os.path.join(tmp, "manifest.json")
        with open(manifest_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        with tarfile.open(target, "w:gz") as tf:
            tf.add(manifest_path, arcname="manifest.json")
            for rel, src in files:
                tf.add(src, arcname=rel, recursive=False)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    bundles = sorted(glob.glob(os.path.join(target_dir, "bundle-*.tar.gz")))
    for old in bundles[:-BUNDLE_KEEP]:
        try:
            os.remove(old)
        except OSError:
            pass
    return {"file": target, "bytes": os.path.getsize(target), "files": len(files),
            "database": database, "version": manifest["version"]}


def list_bundles(out_dir=None):
    target_dir = out_dir or BACKUP_DIR
    out = []
    for path in sorted(glob.glob(os.path.join(target_dir, "bundle-*.tar.gz")),
                       key=os.path.getmtime, reverse=True):
        try:
            out.append({"file": path, "name": os.path.basename(path),
                        "bytes": os.path.getsize(path),
                        "mtime": time.strftime("%Y-%m-%dT%H:%M:%S",
                                               time.localtime(os.path.getmtime(path)))})
        except OSError:
            continue
    return out


def _safe_members(tar):
    for member in tar.getmembers():
        name = member.name or ""
        if name.startswith("/") or ".." in name.split("/"):
            raise RuntimeError("备份包含非法路径: %s" % name)
        if member.issym() or member.islnk():
            raise RuntimeError("备份包含链接，拒绝恢复: %s" % name)
    return tar.getmembers()


def restore_bundle(path, target, apply=False, base="", conf=None, runner=None):
    """恢复全量备份：默认只解压到 target 做校验；apply=True 才覆盖并重启。"""
    if not os.path.isfile(path):
        raise RuntimeError("备份不存在: %s" % path)
    os.makedirs(target, exist_ok=True)
    with tarfile.open(path, "r:gz") as tf:
        _safe_members(tf)
        tf.extractall(target)
    manifest_path = os.path.join(target, "manifest.json")
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    if manifest.get("format") != BUNDLE_FORMAT:
        raise RuntimeError("备份格式不支持: %s" % manifest.get("format"))
    for rel, digest in (manifest.get("files") or {}).items():
        src = os.path.join(target, rel)
        if not os.path.isfile(src):
            raise RuntimeError("备份缺少文件: %s" % rel)
        if _sha256(src) != digest:
            raise RuntimeError("备份文件校验失败: %s" % rel)
    result = {"ok": True, "target": target, "version": manifest.get("version"),
              "files": len(manifest.get("files") or {}), "applied": False}
    if not apply:
        return result
    conf = conf or load_db_config()
    for rel in BUNDLE_FILES:
        src = os.path.join(target, rel)
        if os.path.isfile(src):
            dst = _root(base, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
    # 公开证书也随备份恢复；只接受备份清单里列出的 tls/*.crt，私钥永不打包
    for rel in sorted((manifest.get("files") or {}).keys()):
        if not rel.startswith("etc/gateway/tls/") or not rel.endswith(".crt"):
            continue
        src = os.path.join(target, rel)
        if os.path.isfile(src):
            dst = _root(base, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
    db_file = os.path.join(target, "db", "gateway.sql.gz")
    if os.path.isfile(db_file):
        if not shutil.which("mysql"):
            raise RuntimeError("缺少 mysql 客户端，无法恢复数据库")
        env = dict(os.environ, MYSQL_PWD=conf.get("password") or "")
        with gzip.open(db_file, "rb") as f:
            proc = subprocess.run(["mysql", "-h", str(conf.get("host")),
                                   "-P", str(conf.get("port")), "-u", str(conf.get("user"))],
                                  stdin=f, env=env, capture_output=True, timeout=300)
        if proc.returncode != 0:
            raise RuntimeError("数据库恢复失败: %s"
                               % (proc.stderr or b"").decode("utf-8", "replace")[:300])
        result["database"] = True
    run = runner or subprocess.run
    run(["systemctl", "restart", "gateway-web", "gateway-control",
         "gateway-uplink", "gateway-mqtt-ingest"], timeout=120)
    result["applied"] = True
    return result


def health(db):
    conf = load_db_config()
    log("enabled=%s host=%s:%s db=%s"
        % (conf["enabled"], conf["host"], conf["port"], conf["name"]))
    if not db.enabled:
        return 1
    for table, n in sorted(db.table_counts().items()):
        log("%-18s %s" % (table, n))
    return 0


def main(argv):
    action = argv[1] if len(argv) > 1 else "health"
    cfg = load_config()
    conf = load_db_config()
    db = get_database()
    # 全量备份/恢复不依赖数据库；DB 关闭时仍应能备份配置与状态
    if action not in ("bundle", "backups", "restore"):
        if not db.enabled:
            log("database.enabled=false, 跳过")
            return 0
        reason = db.unavailable_reason()
        if reason:
            log("数据库不可用: %s" % reason)
            return 3
    if action == "cleanup":
        cleanup(db, conf)
    elif action == "backup":
        return backup(db, conf)
    elif action == "bundle":
        out = argv[2] if len(argv) > 2 else None
        result = bundle(cfg, conf, out_dir=out)
        log("bundle ok %s (%d files, %.1f MB, db=%s)"
            % (result["file"], result["files"], result["bytes"] / 1048576.0,
               result["database"]))
    elif action == "backups":
        for item in list_bundles():
            log("%s %d bytes %s" % (item["name"], item["bytes"], item["mtime"]))
    elif action == "restore":
        if len(argv) < 3:
            log("用法: maintenance.py restore <bundle> <target> [--apply --yes]")
            return 2
        target = argv[3] if len(argv) > 3 and not argv[3].startswith("--") else \
            tempfile.mkdtemp(prefix="gw-restore-")
        apply = "--apply" in argv
        if apply and "--yes" not in argv:
            log("拒绝覆盖运行中的配置：--apply 必须同时带 --yes")
            return 2
        result = restore_bundle(argv[2], target, apply=apply, conf=conf)
        log("restore ok target=%s files=%d applied=%s"
            % (target, result["files"], result["applied"]))
    elif action == "health":
        return health(db)
    else:
        log("未知动作: %s (cleanup|backup|bundle|backups|restore|health)" % action)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
