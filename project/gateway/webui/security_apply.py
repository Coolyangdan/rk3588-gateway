#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理面安全落地：Web 自签证书、MQTT TLS/账号/ACL、配置校验与状态。

本模块只做“生成/写文件/调命令”，不直接改 config.yaml；配置页保存后由
handlers 调 apply()。所有路径都支持 base 前缀，便于宿主测试。
"""
import ipaddress
import os
import shutil
import subprocess
import time

DEFAULT_CERT = "/etc/gateway/tls/web.crt"
DEFAULT_KEY = "/etc/gateway/tls/web.key"
DEFAULT_CA = "/etc/gateway/tls/ca.crt"
LEGACY_MOSQ_CONF = "/etc/mosquitto/conf.d/gateway.conf"
DEFAULT_MOSQ_CONF = "/etc/mosquitto/conf.d/90-gateway.conf"
DEFAULT_PASSWD = "/etc/mosquitto/passwd"
DEFAULT_ACL = "/etc/mosquitto/acl"
RESTART_UNITS = ["mosquitto", "gateway-uplink", "gateway-mqtt-ingest",
                 "gateway-health", "gateway-mqtt-cmd"]


class SecurityError(Exception):
    def __init__(self, message, field=None):
        Exception.__init__(self, message)
        self.message = message
        self.field = field


def _path(base, path):
    return os.path.join(base, path.lstrip("/")) if base else path


def _runner_default():
    def run(cmd, timeout=30):
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return run


def _ensure_dir(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)


def _backup(path):
    if os.path.isfile(path):
        dst = "%s.bak-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
        try:
            shutil.copy2(path, dst)
            return dst
        except OSError:
            return None
    return None


def _mosquitto_ids():
    """返回 mosquitto 的 uid/gid；宿主测试环境（如 Windows）无此用户时返回 None。"""
    try:
        import grp
        import pwd
        return pwd.getpwnam("mosquitto").pw_uid, grp.getgrnam("mosquitto").gr_gid
    except (ImportError, KeyError):
        return None


def _share_with_mosquitto(path, mode=0o640, group_only=False):
    """让 mosquitto 用户/组可读 broker 需要的文件；无该用户或失败时静默跳过。"""
    if not path or not os.path.isfile(path):
        return False
    ids = _mosquitto_ids()
    if not ids:
        return False
    uid, gid = ids
    try:
        st = os.stat(path)
        os.chown(path, st.st_uid if group_only else uid, gid)
        os.chmod(path, mode)
        return True
    except OSError:
        return False


def disable_legacy_mosquitto(base=""):
    """禁用镜像遗留的 gateway.conf，避免第二次 1883 监听/匿名访问。

    返回 None（不存在）或 {path, backup, disabled}；重复调用幂等。
    """
    path = _path(base, LEGACY_MOSQ_CONF)
    if not os.path.isfile(path):
        return None
    backup = _backup(path)
    disabled = "%s.disabled-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
    try:
        os.replace(path, disabled)
    except OSError as exc:
        raise SecurityError("禁用旧 mosquitto 配置失败: %s" % exc, "mqtt.tls_enabled")
    return {"path": path, "backup": backup, "disabled": disabled}


def validate(cfg):
    web = ((cfg.get("security") or {}).get("web") or {})
    mqtt = cfg.get("mqtt") or {}
    if web.get("enabled"):
        if not web.get("host") or not web.get("port"):
            raise SecurityError("启用 HTTPS 时必须填管理口地址和端口", "security.web.host")
        try:
            port = int(web.get("port"))
        except (TypeError, ValueError):
            raise SecurityError("管理口端口必须是整数", "security.web.port")
        if not (1024 <= port <= 65535):
            raise SecurityError("管理口端口必须在 1024-65535", "security.web.port")
        raw_nets = str(web.get("allowed_cidrs") or "").strip()
        if not raw_nets:
            raise SecurityError("允许的管理网段不能为空", "security.web.allowed_cidrs")
        for raw in raw_nets.split(","):
            raw = raw.strip()
            if not raw:
                continue
            try:
                ipaddress.ip_network(raw, strict=False)
            except ValueError:
                raise SecurityError("非法管理网段: %s" % raw, "security.web.allowed_cidrs")
    if mqtt.get("tls_enabled"):
        if not mqtt.get("username") or not mqtt.get("password"):
            raise SecurityError("启用 MQTT TLS 时必须设置网关账号和密码", "mqtt.username")
        if not mqtt.get("slave_username") or not mqtt.get("slave_password"):
            raise SecurityError("启用 MQTT TLS 时必须设置从机账号和密码", "mqtt.slave_username")
    if mqtt.get("mtls_enabled"):
        if not mqtt.get("client_cert") or not mqtt.get("client_key"):
            raise SecurityError("启用双向 TLS 时必须填写网关客户端证书和私钥",
                               "mqtt.client_cert")
        try:
            port = int(mqtt.get("mqtts_port") or 8883)
        except (TypeError, ValueError):
            raise SecurityError("MQTTS 端口必须是整数", "mqtt.mqtts_port")
        if not (1024 <= port <= 65535):
            raise SecurityError("MQTTS 端口必须在 1024-65535", "mqtt.mqtts_port")
        if not mqtt.get("tls_enabled"):
            raise SecurityError("启用双向 TLS 时必须同时启用 MQTT TLS", "mqtt.tls_enabled")
    return True


def cert_status(path):
    """不看私钥；返回存在/主题/到期。无 openssl 时只报存在。"""
    out = {"path": path, "present": bool(path and os.path.isfile(path))}
    if not out["present"]:
        return out
    try:
        r = subprocess.run(["openssl", "x509", "-in", path, "-noout", "-subject", "-enddate"],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            for line in (r.stdout or "").splitlines():
                if line.startswith("subject="):
                    out["subject"] = line.split("=", 1)[1].strip()
                elif line.startswith("notAfter="):
                    out["not_after"] = line.split("=", 1)[1].strip()
    except Exception:
        pass
    return out


def status(cfg, base=""):
    web = ((cfg.get("security") or {}).get("web") or {})
    cert = _path(base, web.get("cert") or DEFAULT_CERT)
    key = _path(base, web.get("key") or DEFAULT_KEY)
    ca = _path(base, ((cfg.get("mqtt") or {}).get("tls_ca") or DEFAULT_CA))
    return {
        "web": {"enabled": bool(web.get("enabled")), "host": web.get("host"),
                "port": web.get("port"), "cert": cert_status(cert),
                "key_present": bool(os.path.isfile(key))},
        "mqtt": {"tls_enabled": bool((cfg.get("mqtt") or {}).get("tls_enabled")),
                 "mtls_enabled": bool((cfg.get("mqtt") or {}).get("mtls_enabled")),
                 "port": int((cfg.get("mqtt") or {}).get("mqtts_port") or 8883),
                 "ca": cert_status(ca),
                 "client_cert": cert_status(_path(base, (cfg.get("mqtt") or {}).get("client_cert") or "")),
                 "client_key_present": bool(os.path.isfile(_path(base, (cfg.get("mqtt") or {}).get("client_key") or ""))),
                 "client_ca": cert_status(_path(base, (cfg.get("mqtt") or {}).get("client_ca") or (cfg.get("mqtt") or {}).get("tls_ca") or ""))},
    }


def ensure_self_signed(cert, key, cn="gateway.local", days=825, runner=None, force=False, san=None):
    """生成 Web 自签证书（带 SAN=IP/DNS），已存在且不 force 时跳过。"""
    if os.path.isfile(cert) and os.path.isfile(key) and not force:
        return {"created": False, "cert": cert, "key": key}
    _ensure_dir(cert)
    _ensure_dir(key)
    _backup(cert)
    _backup(key)
    run = runner or _runner_default()
    names = [str(x).strip() for x in (san or []) if str(x).strip()]
    if cn not in names:
        names.insert(0, cn)
    alt = []
    for name in names:
        try:
            ipaddress.ip_address(name)
            alt.append("IP:%s" % name)
        except ValueError:
            alt.append("DNS:%s" % name)
    if "IP:127.0.0.1" not in alt:
        alt.append("IP:127.0.0.1")
    cmd = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
           "-keyout", key, "-out", cert, "-days", str(int(days)),
           "-subj", "/CN=%s" % cn,
           "-addext", "subjectAltName=%s" % ",".join(alt)]
    r = run(cmd, 60)
    if getattr(r, "returncode", 1) != 0:
        raise SecurityError("生成自签证书失败: %s" % (getattr(r, "stderr", "") or "")[-300:])
    try:
        os.chmod(key, 0o600)
        os.chmod(cert, 0o644)
    except OSError:
        pass
    return {"created": True, "cert": cert, "key": key}


def upload_cert(cert_path, key_path, cert_pem, key_pem, base=""):
    """证书上传：只接受 PEM；私钥 600，旧文件备份。"""
    cert_pem = (cert_pem or "").strip()
    key_pem = (key_pem or "").strip()
    if "BEGIN CERTIFICATE" not in cert_pem:
        raise SecurityError("证书必须是 PEM 格式", "security.web.cert")
    if "PRIVATE KEY" not in key_pem:
        raise SecurityError("私钥必须是 PEM 格式", "security.web.key")
    real = []
    for path, body, mode in ((_path(base, cert_path), cert_pem, 0o644),
                             (_path(base, key_path), key_pem, 0o600)):
        _ensure_dir(path)
        _backup(path)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(body + "\n")
        try:
            os.chmod(path, mode)
        except OSError:
            pass
        real.append(path)
    return {"cert": real[0], "key": real[1]}


def render_mosquitto(cfg, base=""):
    mqtt = cfg.get("mqtt") or {}
    conf = [
        "# 由 gateway Web 安全页生成；手工修改会被下一次保存覆盖",
        "per_listener_settings true",
        "listener 1883 127.0.0.1",
        "allow_anonymous false",
        "password_file %s" % _path(base, DEFAULT_PASSWD),
        "acl_file %s" % _path(base, DEFAULT_ACL),
    ]
    if mqtt.get("tls_enabled"):
        ca = _path(base, mqtt.get("tls_ca") or DEFAULT_CA)
        web = ((cfg.get("security") or {}).get("web") or {})
        cert = _path(base, mqtt.get("tls_cert") or web.get("cert") or DEFAULT_CERT)
        key = _path(base, mqtt.get("tls_key") or web.get("key") or DEFAULT_KEY)
        if not os.path.isfile(ca) and os.path.isfile(cert):
            ca = cert
        port = int(mqtt.get("mqtts_port") or 8883)
        host = str(mqtt.get("mqtts_host") or "0.0.0.0")
        conf += [
            "listener %d %s" % (port, host),
            "cafile %s" % ca,
            "certfile %s" % cert,
            "keyfile %s" % key,
            "tls_version tlsv1.2",
            "allow_anonymous false",
            "password_file %s" % _path(base, DEFAULT_PASSWD),
            "acl_file %s" % _path(base, DEFAULT_ACL),
        ]
        if mqtt.get("mtls_enabled"):
            conf += [
                "require_certificate true",
                "use_identity_as_username true",
            ]
    return "\n".join(conf) + "\n"


def render_acl(cfg):
    mqtt = cfg.get("mqtt") or {}
    prefix = (mqtt.get("topic_prefix") or "gateway/rk3588").rstrip("/")
    user = mqtt.get("username") or "gateway"
    slave = mqtt.get("slave_username") or "slave"
    lines = [
        "user %s" % user,
        "topic readwrite %s/#" % prefix,
        "topic read $SYS/#",
        "",
        "user %s" % slave,
        "topic write %s/slave/+/telemetry" % prefix,
        "",
    ]
    if mqtt.get("mtls_enabled"):
        # require_certificate + use_identity_as_username 时 ACL 的用户名是证书 CN。
        gw_cn = str(mqtt.get("mtls_gateway_cn") or "gateway").strip()
        lines.append("# mTLS: 证书 CN 即用户名；从机证书 CN 必须等于 slave id")
        if gw_cn != user:
            lines += [
                "user %s" % gw_cn,
                "topic readwrite %s/#" % prefix,
                "topic read $SYS/#",
                "",
            ]
        lines += ["pattern write %s/slave/%%u/telemetry" % prefix, ""]
    return "\n".join(lines)


def ensure_client_cert(ca_cert, ca_key, client_cert, client_key, cn="gateway",
                       days=825, runner=None, force=False, base=""):
    """用本地 CA 签发网关 MQTT 客户端证书；已有文件且不 force 时跳过。

    板端通常没有独立 CA 私钥：当 cafile 就是 Broker 自签证书时，用 Broker 私钥
    作为 CA key 直接签发客户端证书，mosquitto 的 cafile 仍指向同一张证书。
    """
    if os.path.isfile(client_cert) and os.path.isfile(client_key) and not force:
        return {"created": False, "cert": client_cert, "key": client_key}
    for path, label in ((ca_cert, "CA 证书"), (ca_key, "CA 私钥")):
        if not path or not os.path.isfile(path):
            raise SecurityError("签发客户端证书失败：%s 不存在: %s"
                                % (label, path or "(空)"), "mqtt.client_cert")
    _ensure_dir(client_cert)
    _ensure_dir(client_key)
    run = runner or _runner_default()
    csr = client_cert + ".csr"
    ext = client_cert + ".ext"
    try:
        with open(ext, "w", encoding="utf-8", newline="\n") as f:
            f.write("extendedKeyUsage=clientAuth\n"
                    "keyUsage=digitalSignature,keyEncipherment\n"
                    "subjectAltName=DNS:%s\n" % cn)
        cmds = [
            ["openssl", "genrsa", "-out", client_key, "2048"],
            ["openssl", "req", "-new", "-key", client_key, "-out", csr,
             "-subj", "/CN=%s" % cn],
            ["openssl", "x509", "-req", "-in", csr, "-CA", ca_cert,
             "-CAkey", ca_key, "-CAcreateserial", "-out", client_cert,
             "-days", str(int(days)), "-sha256", "-extfile", ext],
        ]
        for cmd in cmds:
            r = run(cmd, 30)
            if getattr(r, "returncode", 1) != 0:
                raise SecurityError("签发客户端证书失败: %s"
                                    % (getattr(r, "stderr", "") or "")[-300:],
                                    "mqtt.client_cert")
    finally:
        for path in (csr, ext):
            try:
                os.remove(path)
            except OSError:
                pass
    try:
        os.chmod(client_key, 0o600)
        os.chmod(client_cert, 0o644)
    except OSError:
        pass
    return {"created": True, "cert": client_cert, "key": client_key}


def apply(cfg, dry_run=False, runner=None, base="", restart=True):
    """生成证书 + 写 mosquitto 配置/ACL + 设密码 + 重启服务。"""
    validate(cfg)
    web = ((cfg.get("security") or {}).get("web") or {})
    mqtt = cfg.get("mqtt") or {}
    run = runner or _runner_default()
    commands = []
    passwd_cmds = []
    written = []
    cert = _path(base, web.get("cert") or DEFAULT_CERT)
    key = _path(base, web.get("key") or DEFAULT_KEY)
    legacy_disabled = None
    if web.get("enabled") or mqtt.get("tls_enabled"):
        commands.append(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                         "-keyout", key, "-out", cert, "-days", "825"])
        if not dry_run:
            san = [web.get("host") or "", "localhost", "127.0.0.1"]
            res = ensure_self_signed(cert, key, cn="gateway.local", runner=run, san=san)
            if res.get("created"):
                written += [cert, key]
    if mqtt.get("tls_enabled") and not dry_run:
        ca = _path(base, mqtt.get("tls_ca") or DEFAULT_CA)
        if not os.path.isfile(ca) and os.path.isfile(cert):
            _ensure_dir(ca)
            shutil.copy2(cert, ca)
            try:
                os.chmod(ca, 0o644)
            except OSError:
                pass
            written.append(ca)
    if mqtt.get("mtls_enabled") and not dry_run:
        client_cert = _path(base, mqtt.get("client_cert") or "")
        client_key = _path(base, mqtt.get("client_key") or "")
        ca = _path(base, mqtt.get("tls_ca") or DEFAULT_CA)
        # CA 证书缺失时用 Broker 自签证书兜底；CA 私钥优先用 Broker 私钥
        if not os.path.isfile(ca) and os.path.isfile(cert):
            _ensure_dir(ca)
            shutil.copy2(cert, ca)
            written.append(ca)
        ca_key = _path(base, mqtt.get("tls_key") or web.get("key") or DEFAULT_KEY)
        res = ensure_client_cert(ca, ca_key, client_cert, client_key,
                                 cn=str(mqtt.get("mtls_gateway_cn") or "gateway"),
                                 runner=run, base=base)
        if res.get("created"):
            written += [client_cert, client_key]
    if mqtt.get("tls_enabled"):
        conf = render_mosquitto(cfg, base)
        acl = render_acl(cfg)
        passwd_cmds = [["mosquitto_passwd", "-b", "-c", _path(base, DEFAULT_PASSWD),
                        mqtt.get("username"), mqtt.get("password")],
                       ["mosquitto_passwd", "-b", _path(base, DEFAULT_PASSWD),
                        mqtt.get("slave_username"), mqtt.get("slave_password")]]
        commands += passwd_cmds
        if not dry_run:
            legacy_disabled = disable_legacy_mosquitto(base)
            for path, text in ((_path(base, DEFAULT_MOSQ_CONF), conf),
                               (_path(base, DEFAULT_ACL), acl)):
                _ensure_dir(path)
                _backup(path)
                with open(path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(text)
                written.append(path)
    if dry_run:
        legacy = _path(base, LEGACY_MOSQ_CONF)
        return {"ok": True, "dry_run": True, "commands": commands, "written": written,
                "restart": list(RESTART_UNITS),
                "legacy": legacy if (mqtt.get("tls_enabled")
                                     and os.path.isfile(legacy)) else None,
                "mosquitto": render_mosquitto(cfg, base) if mqtt.get("tls_enabled") else None,
                "acl": render_acl(cfg) if mqtt.get("tls_enabled") else None}
    if mqtt.get("tls_enabled"):
        for cmd in passwd_cmds:
            r = run(cmd, 30)
            if getattr(r, "returncode", 1) != 0:
                raise SecurityError("设置 MQTT 密码失败: %s" %
                                    (getattr(r, "stderr", "") or "")[-300:], "mqtt.password")
        # mosquitto 进程会降到 mosquitto 用户运行，broker 的 key/passwd/ACL 必须可读。
        _share_with_mosquitto(_path(base, DEFAULT_PASSWD), 0o640)
        _share_with_mosquitto(_path(base, DEFAULT_ACL), 0o640)
        _share_with_mosquitto(_path(base, mqtt.get("tls_key") or web.get("key") or DEFAULT_KEY),
                              0o640, group_only=True)
    delayed_web = False
    if restart:
        r = run(["systemctl", "try-restart", "--no-block"] + list(RESTART_UNITS), 60)
        if getattr(r, "returncode", 1) not in (0, 1, 5):
            raise SecurityError("重启服务失败: %s" % (getattr(r, "stderr", "") or "")[-300:])
        if web.get("enabled"):
            # 延迟重启 Web，确保本次 HTTP 响应先返回；否则管理页会在响应前断开
            unit = "gw-web-restart-%d" % int(time.time())
            r = run(["systemd-run", "--on-active=3", "--collect", "--unit", unit,
                     "systemctl", "restart", "gateway-web"], 15)
            delayed_web = getattr(r, "returncode", 1) == 0
    return {"ok": True, "dry_run": False, "written": written, "commands": len(commands),
            "restart": list(RESTART_UNITS), "legacy_disabled": legacy_disabled,
            "web_restart_scheduled": delayed_web}
