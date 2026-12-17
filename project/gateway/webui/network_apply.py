#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理面/业务面防火墙策略：渲染、校验、应用、确认与自动回滚。

设计约束：
- 只使用 iptables-legacy 与 /etc/iptables/rules.v4，避免 nft/legacy 双栈；
- 应用后默认 120 秒内必须确认，否则独立 systemd 单元恢复旧规则；
- 所有路径支持 base 前缀，宿主测试不碰真实 /etc、/var。
"""
import hashlib
import ipaddress
import json
import os
import shutil
import secrets
import subprocess
import tempfile
import time

DEFAULT_RULES = "/etc/iptables/rules.v4"
DEFAULT_PENDING = "/var/lib/gateway/network-pending.json"
DEFAULT_APPLIED = "/var/lib/gateway/network-applied.json"
DEFAULT_ROLLBACK = "/opt/gateway/network_rollback.py"
DEFAULT_MGMT_CIDRS = "127.0.0.1/32"


class NetworkError(Exception):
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
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def _net(cfg):
    return ((cfg.get("security") or {}).get("network") or {})


def _web(cfg):
    return ((cfg.get("security") or {}).get("web") or {})


def _split_cidrs(raw):
    out = []
    for item in str(raw or "").replace(";", ",").split(","):
        item = item.strip()
        if item:
            out.append(item)
    return out


def _parse_networks(raw, field):
    nets = []
    for item in _split_cidrs(raw):
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            raise NetworkError("非法网段: %s" % item, field)
    return nets


def _normalize_cidrs(raw, field, ipv4_only=False, label="网段"):
    """解析并规范化白名单：单个 IP 自动成 /32，CIDR 去掉主机位。"""
    out = []
    for item in _split_cidrs(raw):
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise NetworkError("非法%s: %s" % (label, item), field)
        if ipv4_only and net.version != 4:
            raise NetworkError("仅支持 IPv4 单个 IP 或 CIDR: %s" % item, field)
        out.append(str(net))
    return out


def _overlap(a, b):
    for x in a:
        for y in b:
            if x.overlaps(y):
                return True
    return False


def validate(cfg):
    net = _net(cfg)
    forward_enabled = bool(net.get("forward_whitelist_enabled"))
    if forward_enabled:
        if not net.get("enabled"):
            raise NetworkError("启用转发白名单前必须启用管理/业务网络隔离",
                               "security.network.forward_whitelist_enabled")
        forward = _normalize_cidrs(net.get("forward_whitelist") or "",
                                   "security.network.forward_whitelist",
                                   ipv4_only=True, label="转发白名单源地址")
        if not forward:
            raise NetworkError("启用转发白名单时转发白名单不能为空",
                               "security.network.forward_whitelist")
    if not net.get("enabled"):
        return True
    mgmt_if = str(net.get("management_if") or "").strip()
    wan_if = str(net.get("wan_if") or "").strip()
    business_if = str(net.get("business_if") or "").strip()
    if not mgmt_if:
        raise NetworkError("启用网络隔离时必须填写管理口", "security.network.management_if")
    if not wan_if:
        raise NetworkError("启用网络隔离时必须填写 WAN 口", "security.network.wan_if")
    mgmt = _parse_networks(_web(cfg).get("allowed_cidrs") or DEFAULT_MGMT_CIDRS,
                           "security.web.allowed_cidrs")
    if not mgmt:
        raise NetworkError("管理网段不能为空", "security.web.allowed_cidrs")
    business = _parse_networks(net.get("business_cidrs") or "", "security.network.business_cidrs")
    if business and not business_if:
        raise NetworkError("填写业务白名单前必须先设置业务口", "security.network.business_if")
    if business and _overlap(mgmt, business):
        raise NetworkError("管理网段与业务网段不能重叠", "security.network.business_cidrs")
    try:
        seconds = int(net.get("rollback_seconds") or 120)
    except (TypeError, ValueError):
        raise NetworkError("回滚时间必须是整数", "security.network.rollback_seconds")
    if not (30 <= seconds <= 600):
        raise NetworkError("回滚时间必须在 30-600 秒", "security.network.rollback_seconds")
    if str(net.get("forward_default") or "drop") not in ("drop", "accept"):
        raise NetworkError("转发默认策略只能是 drop 或 accept", "security.network.forward_default")
    return True


def _render_stateless(cfg, mgmt_if, wan_if, business_if, mgmt, business,
                      allow_ssh, allow_http, forward_default,
                      forward_enabled=False, forward=None):
    """无 xt_conntrack/xt_policy 内核上的降级规则。

    这类内核常见于裁剪过的 ARM 板端：只有基本 match，无法做状态跟踪，
    因此显式放行管理/业务端口、IPsec 端口和常见出站响应源端口，其余丢弃。
    安全性弱于有状态模式，status.applied 会记录 stateful=false 供页面提示。
    """
    lines = [
        "# 由 gateway 安全页生成（无状态降级模式）；手工修改会被下一次应用覆盖",
        "*nat",
        ":PREROUTING ACCEPT [0:0]",
        ":INPUT ACCEPT [0:0]",
        ":OUTPUT ACCEPT [0:0]",
        ":POSTROUTING ACCEPT [0:0]",
        "-A POSTROUTING -o %s -j MASQUERADE" % wan_if,
        "COMMIT",
        "*filter",
        ":INPUT DROP [0:0]",
        ":FORWARD %s [0:0]" % forward_default.upper(),
        ":OUTPUT ACCEPT [0:0]",
        "-A INPUT -i lo -j ACCEPT",
        "-A INPUT -p icmp --icmp-type echo-request -j ACCEPT",
        "-A INPUT -p icmp --icmp-type echo-reply -j ACCEPT",
    ]
    if allow_ssh:
        for cidr in mgmt:
            lines.append("-A INPUT -s %s -i %s -p tcp --dport 22 -j ACCEPT" % (cidr, mgmt_if))
    for cidr in mgmt:
        lines.append("-A INPUT -s %s -i %s -p tcp --dport 8443 -j ACCEPT" % (cidr, mgmt_if))
    if allow_http:
        for cidr in mgmt:
            lines.append("-A INPUT -s %s -i %s -p tcp --dport 8080 -j ACCEPT" % (cidr, mgmt_if))
    lines.append("-A INPUT -i lo -p tcp --dport 1883 -j ACCEPT")
    if business_if:
        for cidr in business:
            lines.append("-A INPUT -s %s -i %s -p tcp --dport 8883 -j ACCEPT" % (cidr, business_if))
            lines.append("-A INPUT -s %s -i %s -p tcp --dport 4840 -j ACCEPT" % (cidr, business_if))
    # IPsec：没有 xt_policy 时按 UDP 500/4500 与 ESP 放行（仅 WAN 入站）。
    for proto, port in (("udp", 500), ("udp", 4500)):
        lines.append("-A INPUT -i %s -p %s --dport %d -j ACCEPT" % (wan_if, proto, port))
    lines.append("-A INPUT -i %s -p esp -j ACCEPT" % wan_if)
    # 无状态模式无法匹配 RELATED/ESTABLISHED，放行常见出站请求的响应源端口。
    for proto, port in (("udp", 53), ("udp", 123), ("tcp", 80), ("tcp", 443),
                        ("tcp", 1883), ("tcp", 8883)):
        lines.append("-A INPUT -p %s --sport %d -j ACCEPT" % (proto, port))
    lines.append("-A INPUT -j DROP")
    if forward_enabled:
        for cidr in (forward or []):
            lines.append("-A FORWARD -s %s -i %s -o %s -j ACCEPT" % (cidr, mgmt_if, wan_if))
        lines.append("-A FORWARD -i %s -o %s -j DROP" % (mgmt_if, wan_if))
    else:
        lines.append("-A FORWARD -i %s -o %s -j ACCEPT" % (mgmt_if, wan_if))
    lines.append("-A FORWARD -i %s -o %s -j ACCEPT" % (wan_if, mgmt_if))
    lines.append("-A FORWARD -i %s -p esp -j ACCEPT" % wan_if)
    lines.append("-A FORWARD -j %s" % forward_default.upper())
    lines.append("COMMIT")
    return "\n".join(lines) + "\n"


def render_rules(cfg, stateful=True):
    validate(cfg)
    net = _net(cfg)
    web = _web(cfg)
    mgmt_if = str(net.get("management_if") or "eth0")
    wan_if = str(net.get("wan_if") or "wlan0")
    business_if = str(net.get("business_if") or "").strip()
    mgmt = _normalize_cidrs(web.get("allowed_cidrs") or DEFAULT_MGMT_CIDRS,
                            "security.web.allowed_cidrs")
    business = _normalize_cidrs(net.get("business_cidrs") or "",
                                "security.network.business_cidrs")
    forward_enabled = bool(net.get("forward_whitelist_enabled"))
    forward = (_normalize_cidrs(net.get("forward_whitelist") or "",
                                "security.network.forward_whitelist",
                                ipv4_only=True, label="转发白名单源地址")
               if forward_enabled else [])
    allow_ssh = bool(net.get("allow_ssh", True))
    allow_http = bool(net.get("allow_http_8080", True))
    forward_default = str(net.get("forward_default") or "drop")
    if not stateful:
        return _render_stateless(cfg, mgmt_if, wan_if, business_if, mgmt, business,
                                 allow_ssh, allow_http, forward_default,
                                 forward_enabled, forward)

    lines = [
        "# 由 gateway 安全页生成；手工修改会被下一次应用覆盖",
        "*nat",
        ":PREROUTING ACCEPT [0:0]",
        ":INPUT ACCEPT [0:0]",
        ":OUTPUT ACCEPT [0:0]",
        ":POSTROUTING ACCEPT [0:0]",
    ]
    # 保留 IPsec 流豁免；对端网段不在这里硬编码，由 ipsec.env 的规则单独维护。
    lines += ["-A POSTROUTING -o %s -j MASQUERADE" % wan_if, "COMMIT", "*filter",
              ":INPUT DROP [0:0]", ":FORWARD %s [0:0]" % forward_default.upper(),
              ":OUTPUT ACCEPT [0:0]",
              "-A INPUT -i lo -j ACCEPT",
              "-A INPUT -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT",
              "-A INPUT -p icmp --icmp-type echo-request -m limit --limit 4/sec -j ACCEPT"]
    if allow_ssh:
        for cidr in mgmt:
            lines.append("-A INPUT -s %s -i %s -p tcp --dport 22 -j ACCEPT" % (cidr, mgmt_if))
    for cidr in mgmt:
        lines.append("-A INPUT -s %s -i %s -p tcp --dport 8443 -j ACCEPT" % (cidr, mgmt_if))
    if allow_http:
        for cidr in mgmt:
            lines.append("-A INPUT -s %s -i %s -p tcp --dport 8080 -j ACCEPT" % (cidr, mgmt_if))
    lines.append("-A INPUT -i lo -p tcp --dport 1883 -j ACCEPT")
    if business_if:
        for cidr in business:
            lines.append("-A INPUT -s %s -i %s -p tcp --dport 8883 -j ACCEPT" % (cidr, business_if))
            lines.append("-A INPUT -s %s -i %s -p tcp --dport 4840 -j ACCEPT" % (cidr, business_if))
    lines += ["-A INPUT -j DROP",
              "-A FORWARD -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT"]
    if forward_enabled:
        for cidr in forward:
            lines.append("-A FORWARD -s %s -i %s -o %s -j ACCEPT" % (cidr, mgmt_if, wan_if))
        lines.append("-A FORWARD -i %s -o %s -j DROP" % (mgmt_if, wan_if))
    else:
        lines.append("-A FORWARD -i %s -o %s -j ACCEPT" % (mgmt_if, wan_if))
    lines.append("-A FORWARD -i %s -o %s -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT" % (wan_if, mgmt_if))
    # IPsec 解密后的流量在 filter 中不带 -i/-o 的明文语义，使用 policy 匹配；
    # 若内核没有 xt_policy，iptables-restore --test 会失败并触发回滚，不会半应用。
    lines += ["-A FORWARD -m policy --dir in --pol ipsec -j ACCEPT",
              "-A FORWARD -m policy --dir out --pol ipsec -j ACCEPT",
              "-A FORWARD -j %s" % forward_default.upper(), "COMMIT"]
    return "\n".join(lines) + "\n"


def rules_sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default if default is not None else {}


def _write_json(path, data):
    _ensure_dir(path)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def status(cfg, base=""):
    net = _net(cfg)
    pending = _read_json(_path(base, DEFAULT_PENDING), {})
    applied = _read_json(_path(base, DEFAULT_APPLIED), {})
    rules = _path(base, DEFAULT_RULES)
    return {
        "enabled": bool(net.get("enabled")),
        "management_if": net.get("management_if"),
        "wan_if": net.get("wan_if"),
        "business_if": net.get("business_if"),
        "management_cidrs": _split_cidrs(_web(cfg).get("allowed_cidrs") or DEFAULT_MGMT_CIDRS),
        "business_cidrs": _split_cidrs(net.get("business_cidrs") or ""),
        "forward_whitelist_enabled": bool(net.get("forward_whitelist_enabled")),
        "forward_whitelist": _split_cidrs(net.get("forward_whitelist") or ""),
        "allow_ssh": bool(net.get("allow_ssh", True)),
        "allow_http_8080": bool(net.get("allow_http_8080", True)),
        "forward_default": net.get("forward_default") or "drop",
        "rollback_seconds": int(net.get("rollback_seconds") or 120),
        "rules_present": os.path.isfile(rules),
        "rules_sha256": applied.get("rules_sha256"),
        "applied_at": applied.get("applied_at"),
        "stateful": applied.get("stateful"),
        "pending": ({"token": pending.get("token"), "expires_at": pending.get("expires_at"),
                     "rollback_at": pending.get("rollback_at"), "rules_sha256": pending.get("rules_sha256"),
                     "stateful": pending.get("stateful")}
                    if pending.get("token") else None),
    }


def _cancel_unit(run, unit):
    if unit:
        # systemd-run --on-active 生成同名 .timer；只停 .service 会让
        # 定时器继续等待并在确认后误触发回滚。两个名字分别尝试。
        for name in (unit, unit + ".timer"):
            try:
                run(["systemctl", "stop", name], 10)
            except Exception:
                pass


def apply(cfg, dry_run=False, runner=None, base="", rollback_seconds=None, schedule=True):
    validate(cfg)
    if not _net(cfg).get("enabled") and not dry_run:
        raise NetworkError("请先在安全页启用“管理/业务网络隔离”")
    run = runner or _runner_default()
    rules = _path(base, DEFAULT_RULES)
    old_text = None
    if os.path.isfile(rules):
        try:
            with open(rules, "r", encoding="utf-8") as f:
                old_text = f.read()
        except OSError:
            old_text = None
    fd, tmp = tempfile.mkstemp(prefix="gateway-rules-", suffix=".v4")
    os.close(fd)

    def _write_and_test(text):
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return run(["iptables-restore", "--test", tmp], 20)

    try:
        # 优先有状态规则；裁剪内核缺 xt_conntrack/xt_policy 时自动降级。
        text = render_rules(cfg, stateful=True)
        sha = rules_sha(text)
        test = _write_and_test(text)
        stateful_used = True
        if getattr(test, "returncode", 1) != 0:
            stateful_used = False
            text = render_rules(cfg, stateful=False)
            sha = rules_sha(text)
            test = _write_and_test(text)
        if getattr(test, "returncode", 1) != 0:
            raise NetworkError("防火墙规则语法/内核匹配检查失败: %s" %
                               (getattr(test, "stderr", "") or "")[-400:])
        if dry_run:
            return {"ok": True, "dry_run": True, "rules": text, "sha256": sha,
                    "stateful": stateful_used,
                    "test_stdout": getattr(test, "stdout", "") or "",
                    "test_stderr": getattr(test, "stderr", "") or ""}
        _ensure_dir(rules)
        if old_text is not None:
            backup = "%s.bak-%s" % (rules, time.strftime("%Y%m%d-%H%M%S"))
            shutil.copy2(rules, backup)
        else:
            backup = None
        shutil.copy2(tmp, rules)
        applied = run(["iptables-restore", rules], 20)
        if getattr(applied, "returncode", 1) != 0:
            if old_text is not None:
                with open(rules, "w", encoding="utf-8", newline="\n") as f:
                    f.write(old_text)
            raise NetworkError("应用防火墙失败: %s" % (getattr(applied, "stderr", "") or "")[-400:])
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    token = secrets.token_hex(16)
    seconds = int(rollback_seconds or _net(cfg).get("rollback_seconds") or 120)
    now = time.time()
    pending = {"token": token, "rules_sha256": sha, "backup": backup,
               "stateful": stateful_used,
               "applied_at": int(now), "expires_at": int(now + seconds),
               "rollback_at": int(now + seconds), "old_rules": old_text}
    pending_path = _path(base, DEFAULT_PENDING)
    _write_json(pending_path, pending)
    unit = "gw-net-rollback-%s" % token
    scheduled = False
    if schedule and not base:
        try:
            cmd = ["systemd-run", "--on-active=%d" % seconds, "--collect", "--unit", unit,
                   "/usr/bin/python3", _path(base, DEFAULT_ROLLBACK), token]
            r = run(cmd, 20)
            scheduled = getattr(r, "returncode", 1) == 0
            if not scheduled:
                # 调度失败时立即回滚，避免策略无人确认地常驻
                _restore_rules(run, rules, old_text)
                _write_json(pending_path, {})
                raise NetworkError("启动自动回滚定时器失败，已恢复旧规则: %s" %
                                   (getattr(r, "stderr", "") or "")[-300:])
        except NetworkError:
            raise
        except Exception as exc:
            _restore_rules(run, rules, old_text)
            _write_json(pending_path, {})
            raise NetworkError("启动自动回滚失败，已恢复旧规则: %s" % exc)
    return {"ok": True, "dry_run": False, "sha256": sha, "backup": backup,
            "stateful": stateful_used,
            "commit_token": token, "expires_at": int(now + seconds),
            "rollback_seconds": seconds, "scheduled": scheduled, "unit": unit}


def _restore_rules(run, rules, old_text):
    if old_text is None:
        return
    try:
        with open(rules, "w", encoding="utf-8", newline="\n") as f:
            f.write(old_text)
        run(["iptables-restore", rules], 20)
    except Exception:
        pass


def confirm(token, base="", runner=None):
    run = runner or _runner_default()
    pending_path = _path(base, DEFAULT_PENDING)
    pending = _read_json(pending_path, {})
    if not pending or not pending.get("token"):
        raise NetworkError("没有待确认的网络策略")
    if not token or token != pending.get("token"):
        raise NetworkError("确认令牌不匹配")
    unit = "gw-net-rollback-%s" % token
    _cancel_unit(run, unit)
    applied = {"token": token, "rules_sha256": pending.get("rules_sha256"),
               "stateful": pending.get("stateful"),
               "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "backup": pending.get("backup"), "old_rules": pending.get("old_rules")}
    _write_json(_path(base, DEFAULT_APPLIED), applied)
    _write_json(pending_path, {})
    if not base:
        try:
            run(["netfilter-persistent", "save"], 20)
        except Exception:
            pass
    return {"ok": True, "applied_at": applied["applied_at"], "rules_sha256": applied["rules_sha256"]}


def rollback(token=None, base="", runner=None):
    run = runner or _runner_default()
    pending_path = _path(base, DEFAULT_PENDING)
    pending = _read_json(pending_path, {})
    applied = _read_json(_path(base, DEFAULT_APPLIED), {})
    chosen = pending or applied
    if not chosen:
        raise NetworkError("没有可回滚的网络策略")
    if token and chosen.get("token") and token != chosen.get("token"):
        raise NetworkError("回滚令牌不匹配")
    rules = _path(base, DEFAULT_RULES)
    old_text = chosen.get("old_rules")
    if old_text is None and chosen.get("backup") and os.path.isfile(chosen["backup"]):
        try:
            with open(chosen["backup"], "r", encoding="utf-8") as f:
                old_text = f.read()
        except OSError:
            old_text = None
    if old_text is None:
        # 首次应用时没有旧文件；回滚等价于移除本次生成的规则。
        try:
            if os.path.exists(rules):
                os.unlink(rules)
        except OSError as exc:
            raise NetworkError("删除本次规则失败: %s" % exc)
        _cancel_unit(run, "gw-net-rollback-%s" % (chosen.get("token") or ""))
        _write_json(pending_path, {})
        _write_json(_path(base, DEFAULT_APPLIED), {})
        return {"ok": True, "rolled_back": True, "rules_present": False}
    with open(rules, "w", encoding="utf-8", newline="\n") as f:
        f.write(old_text)
    r = run(["iptables-restore", rules], 20)
    if getattr(r, "returncode", 1) != 0:
        raise NetworkError("恢复旧规则失败: %s" % (getattr(r, "stderr", "") or "")[-300:])
    _cancel_unit(run, "gw-net-rollback-%s" % (chosen.get("token") or ""))
    _write_json(pending_path, {})
    _write_json(_path(base, DEFAULT_APPLIED), {})
    if not base:
        try:
            run(["netfilter-persistent", "save"], 20)
        except Exception:
            pass
    return {"ok": True, "rolled_back": True, "rules_present": os.path.isfile(rules)}
