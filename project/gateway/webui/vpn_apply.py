#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IPsec 配置应用: 把页面参数映射为 install-ipsec.sh 的环境变量。

支持三种认证:
  - eap-aka: 现有 EAP-AKA 客户端
  - psk:     预共享密钥, 支持 initiator/responder/both
  - cert:    X.509 双向证书, 支持 initiator/responder/both

只负责参数拼装与脚本调用；配置清理、证书校验由安装脚本负责。
"""
import os
import re
import subprocess
import time

DEFAULT_SCRIPT = "/opt/gateway/ipsec/install-ipsec.sh"
CERT_DIR = "/etc/swanctl"
CERT_PATH = os.path.join(CERT_DIR, "x509", "gateway.pem")
KEY_PATH = os.path.join(CERT_DIR, "private", "gateway.key")
CA_PATH = os.path.join(CERT_DIR, "x509ca", "ca.pem")
AUTHS = ("eap-aka", "psk", "cert")
MODES = ("initiator", "responder", "both")


class VpnApplyError(ValueError):
    """带字段定位的应用参数错误。"""

    def __init__(self, message, field=""):
        ValueError.__init__(self, message)
        self.message = message
        self.field = field


def _field(path):
    return path if path.startswith("vpn.") else "vpn." + path


def _need(vpn, path, label):
    value = str(vpn.get(path) or "").strip()
    if not value:
        raise VpnApplyError("%s 不能为空" % label, _field(path))
    return value


def _hex32(vpn, path, label):
    value = _need(vpn, path, label)
    if not re.fullmatch(r"[0-9a-fA-F]{32}", value):
        raise VpnApplyError("%s 必须是 32 位十六进制" % label, _field(path))
    return value.lower()


def _cidr(value, path):
    # 配置层已做完整校验；这里做一次轻量兜底，防止直接调用 API 绕过 schema。
    if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}/\d{1,2}", value):
        raise VpnApplyError("必须是 IPv4 网段", path)
    return value


def _identity(value, path, label):
    if value == "%any":
        return value
    if not re.fullmatch(r"[A-Za-z0-9@._:+-]{1,64}", value):
        raise VpnApplyError("%s 只能包含字母数字及 @ . _ : + -" % label, path)
    return value


def _proposal(vpn, key, label):
    value = str(vpn.get(key) or "").strip()
    token = r"[a-z0-9][a-z0-9-]*"
    if not re.fullmatch(r"%s(?:,%s)*" % (token, token), value):
        raise VpnApplyError("%s 格式不正确" % label, _field(key))
    return value


def _psk_value(value):
    value = str(value or "")
    if not (8 <= len(value) <= 128) or re.search(r'[\s"\\]', value):
        raise VpnApplyError(
            "PSK 需 8-128 位，且不能包含空白、双引号或反斜杠", "vpn.psk")
    return value


def _mode(vpn, auth):
    raw = str(vpn.get("mode") or "initiator").strip()
    if raw not in MODES:
        raise VpnApplyError("隧道角色必须是 initiator/responder/both", "vpn.mode")
    if auth == "eap-aka":
        return "initiator"
    return raw


def _cert_dir():
    return os.environ.get("VPN_CERT_DIR") or CERT_DIR


def _cert_paths():
    root = _cert_dir()
    return (os.path.join(root, "x509", "gateway.pem"),
            os.path.join(root, "private", "gateway.key"),
            os.path.join(root, "x509ca", "ca.pem"))


def build_env(cfg, dry_run=False):
    """返回 install-ipsec.sh 的环境变量字典（不含 os.environ）。

    校验失败抛 VpnApplyError；错误字段使用 schema 的 path，便于前端定位。
    """
    vpn = (cfg or {}).get("vpn") or {}
    if not isinstance(vpn, dict):
        raise VpnApplyError("vpn 配置必须是对象", "vpn")
    if not dry_run and not vpn.get("enabled"):
        raise VpnApplyError("请先启用隧道", "vpn.enabled")

    auth = str(vpn.get("auth") or "eap-aka").strip()
    if auth not in AUTHS:
        raise VpnApplyError("认证方式必须是 eap-aka/psk/cert 之一", "vpn.auth")
    mode = _mode(vpn, auth)

    local_id = _identity(_need(vpn, "local_id", "IPSEC左侧ID"), "vpn.local_id", "IPSEC左侧ID")
    remote_id = _identity(_need(vpn, "remote_id", "IPSEC右侧ID"), "vpn.remote_id", "IPSEC右侧ID")
    remote_gw = str(vpn.get("remote_gw") or "").strip()
    if mode in ("initiator", "both") and auth in ("psk", "cert"):
        if not remote_gw:
            raise VpnApplyError("主动发起或双向模式需要填写 IPSEC 网关", "vpn.remote_gw")
    if remote_gw and not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", remote_gw):
        raise VpnApplyError("必须是 IP 或主机名", "vpn.remote_gw")

    local_net = _cidr(_need(vpn, "local_net", "本地网段"), "vpn.local_net")
    remote_net = _cidr(_need(vpn, "remote_net", "IPSEC右侧掩码"), "vpn.remote_net")
    ike = _proposal(vpn, "ike_proposal", "IKE 算法")
    esp = _proposal(vpn, "esp_proposal", "ESP 算法")

    env = {
        "AUTH": auth,
        "MODE": mode,
        "REMOTE_GW": remote_gw,
        "LOCAL_ID": local_id,
        "REMOTE_ID": remote_id,
        "LOCAL_NET": local_net,
        "REMOTE_NET": remote_net,
        "IKE_PROPOSALS": ike,
        "ESP_PROPOSALS": esp,
        "DRY_RUN": "1" if dry_run else "0",
    }

    if auth == "eap-aka":
        eap_id = str(vpn.get("eap_id") or "").strip()
        if not eap_id and re.fullmatch(r"\d{14,16}", local_id):
            eap_id = local_id
        if not re.fullmatch(r"\d{14,16}", eap_id):
            raise VpnApplyError(
                "EAP-AKA 需要 14-16 位数字 IMSI；请填写高级参数里的 EAP 身份",
                "vpn.eap_id")
        env.update({
            "EAP_ID": eap_id,
            "AKA_IMSI": eap_id,
            "AKA_K": _hex32(vpn, "aka_k", "KI"),
            "AKA_OPC": _hex32(vpn, "aka_opc", "OPC"),
        })
        return env

    if auth == "psk":
        psk = str(vpn.get("psk") or "").strip()
        psk_path = os.path.join(_cert_dir(), "psk.txt")
        if psk:
            env["VPN_PSK"] = _psk_value(psk)
            env["VPN_PSK_FORCE"] = "1"
        elif not os.path.isfile(psk_path):
            raise VpnApplyError(
                "首次使用 PSK 必须填写预共享密钥（板端还没有 psk.txt）", "vpn.psk")
        return env

    # cert
    cert, key, ca = _cert_paths()
    missing = [(cert, "vpn.cert_local"), (key, "vpn.cert_key"), (ca, "vpn.cert_ca")]
    for path, field in missing:
        if not os.path.isfile(path) or os.path.getsize(path) <= 0:
            raise VpnApplyError(
                "证书模式缺文件 %s，请上传或板端生成" % path, field)
    env.update({
        "CERT_DIR": _cert_dir(),
        "LOCAL_CERT": cert,
        "LOCAL_KEY": key,
        "CA_CERT": ca,
    })
    mode = env["MODE"]
    if mode in ("responder", "both"):
        pool = str(vpn.get("pool_cidr") or "10.98.0.0/24").strip()
        env["POOL_CIDR"] = _cidr(pool, "vpn.pool_cidr")
    return env


def run_apply(cfg, dry_run=False, script=None, runner=None, timeout=120):
    """调用安装脚本；返回 {ok, dry_run, exit_code, elapsed_ms, output, timed_out}。"""
    env_args = build_env(cfg, dry_run=dry_run)
    script = script or os.environ.get("GATEWAY_IPSEC_SCRIPT") or DEFAULT_SCRIPT
    if not os.path.exists(script):
        raise VpnApplyError("安装脚本不存在: %s" % script, "vpn")
    env = os.environ.copy()
    env.update(env_args)
    run = runner or subprocess.run
    started = time.monotonic()
    try:
        proc = run([script], env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") + (exc.stderr or "")
        return {"ok": False, "dry_run": bool(dry_run), "exit_code": None,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "output": out[-4000:], "timed_out": True}
    output = ((proc.stdout or "") + (proc.stderr or ""))[-4000:]
    return {"ok": proc.returncode == 0, "dry_run": bool(dry_run),
            "exit_code": proc.returncode,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "output": output, "timed_out": False}
