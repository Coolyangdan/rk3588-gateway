#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机 P0 静态检查: IPsec 交付物的自洽性。

覆盖: config.yaml 可解析 / 模板与安装脚本的变量同步 / 不泄漏真 PSK /
      shell 语法 / CRLF / python 可编译 / control_service 真的上报了 vpn。
运行: python tools/test_ipsec_config.py
"""
import os
import py_compile
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
GW = os.path.join(ROOT, "project", "gateway")
IPSEC = os.path.join(GW, "ipsec")
sys.path.insert(0, GW)

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  [PASS] %s %s" % (name, detail))
    else:
        FAIL.append(name)
        print("  [FAIL] %s %s" % (name, detail))


def read(p):
    with open(p, "r", encoding="utf-8", newline="") as f:
        return f.read()


print("== 1. config.yaml 能被项目自己的 load_config 解析 ==")
from common import load_config, read_vpn_status  # noqa: E402

cfg = load_config(os.path.join(GW, "config.yaml"))
check("解析成功", isinstance(cfg, dict), type(cfg).__name__)

print("== 2. vpn 段字段齐全且类型对 ==")
vpn = cfg.get("vpn") or {}
need = ["enabled", "auth", "status_cmd", "status_timeout", "status_interval",
        "local_net", "remote_net", "remote_gw"]
for k in need:
    check("vpn.%s 存在" % k, k in vpn, repr(vpn.get(k)))
check("enabled 是 bool", isinstance(vpn.get("enabled"), bool), repr(vpn.get("enabled")))
check("status_timeout 是数字且 >0",
      isinstance(vpn.get("status_timeout"), (int, float)) and vpn["status_timeout"] > 0,
      repr(vpn.get("status_timeout")))
check("status_interval >= 1 秒(防每秒 spawn)",
      isinstance(vpn.get("status_interval"), (int, float)) and vpn["status_interval"] >= 1,
      repr(vpn.get("status_interval")))
CIDR = re.compile(r"^\d+\.\d+\.\d+\.\d+/\d+$")
check("local_net 是 CIDR", bool(CIDR.match(str(vpn.get("local_net")))), str(vpn.get("local_net")))
check("remote_net 是 CIDR", bool(CIDR.match(str(vpn.get("remote_net")))), str(vpn.get("remote_net")))

print("== 3. 阶段1 的既有配置没被改坏(回归) ==")
for sec, keys in [("gateway", ["device_id", "site"]),
                  ("storage", ["db_path", "max_rows"]),
                  ("modbus", ["mode", "host", "port", "unit_id", "regs"]),
                  ("mqtt", ["host", "port", "topic_prefix", "qos"]),
                  ("detect", ["enabled", "model", "weight", "source"])]:
    check("%s 段还在" % sec, sec in cfg and isinstance(cfg[sec], dict))
    for k in keys:
        check("%s.%s 还在" % (sec, k), k in (cfg.get(sec) or {}))
check("规则条数仍为 3", len(cfg.get("rules") or []) == 3, len(cfg.get("rules") or []))
check("模型文件名没改", str(cfg["detect"]["model"]).endswith("pcb_finetune_fp16.rknn"),
      cfg["detect"]["model"])

print("== 4. swanctl 模板: 占位符齐全, 渲染后不残留 ==")
tpl = read(os.path.join(IPSEC, "swanctl.conf.tpl"))
PLACEHOLDERS = ["LOCAL_NET", "REMOTE_NET", "REMOTE_GW", "LOCAL_ID", "REMOTE_ID",
                "IKE_PROPOSALS", "ESP_PROPOSALS"]
for p in PLACEHOLDERS:
    check("模板含 @%s@" % p, ("@%s@" % p) in tpl)

sample = {"LOCAL_NET": "192.168.10.0/24", "REMOTE_NET": "192.168.20.0/24",
          "REMOTE_GW": "203.0.113.9", "LOCAL_ID": "gateway@atk",
          "REMOTE_ID": "peer@plant",
          "IKE_PROPOSALS": "aes256gcm16-prfsha256-ecp256",
          "ESP_PROPOSALS": "aes256gcm16-ecp256",
          "POOL_ADDRS": "10.99.0.2-10.99.0.254", "POOL_CIDR": "10.99.0.0/24"}
rendered = tpl
for k, v in sample.items():
    rendered = rendered.replace("@%s@" % k, v)
left = re.findall(r"@[A-Z_]+@", rendered)
check("渲染后无残留占位符", not left, str(left))
check("渲染后含 connections {", "connections {" in rendered)
check("渲染后含 child 名 net-net", "net-net {" in rendered)
check("渲染后 local_ts 正确", "local_ts  = 192.168.10.0/24" in rendered)
check("渲染后 remote_addrs 正确", "remote_addrs = 203.0.113.9" in rendered)
check("用了 AEAD 而不是依赖 authenc", "aes256gcm16-ecp256" in rendered)
check("有 dpd 掉线自愈", "dpd_action" in rendered and "restart" in rendered)

print("== 4b. 响应方(服务端)模板: remote_addrs=%any, 等对端连入 ==")
rtpl = read(os.path.join(IPSEC, "swanctl-responder.conf.tpl"))
RPLACE = ["LOCAL_NET", "REMOTE_NET", "LOCAL_ID", "REMOTE_ID",
              "IKE_PROPOSALS", "ESP_PROPOSALS"]
for p in RPLACE:
    check("响应方模板含 @%s@" % p, ("@%s@" % p) in rtpl)
check("响应方模板不含 @REMOTE_GW@", "@REMOTE_GW@" not in rtpl)
rrend = rtpl
for k, v in sample.items():
    rrend = rrend.replace("@%s@" % k, v)
rleft = re.findall(r"@[A-Z_]+@", rrend)
check("响应方渲染后无残留占位符", not rleft, str(rleft))
check("响应方连接名 gateway-responder", "gateway-responder {" in rrend)
check("响应方 remote_addrs = %any", re.search(r"remote_addrs\s*=\s*%any", rrend) is not None)
check("响应方 start_action = none(不主动发起)", re.search(r"start_action\s*=\s*none", rrend) is not None)
check("响应方 close_action = none", re.search(r"close_action\s*=\s*none", rrend) is not None)
check("响应方 unique = replace(重连不堆 SA)", re.search(r"unique\s*=\s*replace", rrend) is not None)
check("响应方 local_ts 渲染正确", re.search(r"local_ts\s*=\s*192\.168\.10\.0/24", rrend) is not None)
check("响应方 remote_ts 渲染正确", re.search(r"remote_ts\s*=\s*192\.168\.20\.0/24", rrend) is not None)
check("响应方 remote id 渲染正确(身份白名单)", re.search(r"id\s*=\s*peer@plant", rrend) is not None)
check("响应方也用 AEAD", "aes256gcm16-ecp256" in rrend)
check("响应方仍有 dpd 掉线自愈", "dpd_action" in rrend and "restart" in rrend)

print("== 5. 安装脚本给每个占位符都写了 sed 规则(防漏改) ==")
inst = read(os.path.join(IPSEC, "install-ipsec.sh"))
for p in PLACEHOLDERS:
    check("install 里有 sed @%s@" % p, ("s|@%s@|" % p) in inst)
check("dry-run 开关存在", "DRY_RUN" in inst)
check("不覆盖已有 PSK", "PSK 已存在, 不覆盖" in inst)
check("写 PSK 后 chmod 600", "chmod 600" in inst)
check("幂等: 先 -C 再 -I nat 规则", "-C POSTROUTING" in inst and "-I POSTROUTING 1" in inst)
check("会关掉 legacy starter(防抢 socket)", "systemctl disable --now strongswan-starter" in inst)
check("MTU 改动默认关闭(需 APPLY_MTU=1)", 'APPLY_MTU="0"' in inst)
# 公网 IP 硬编码检查: 只允许 RFC1918 内网段和 RFC5737 文档保留段
IPV4 = re.compile(r"\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b")


# 连通性探测用的公网目标, 出现在脚本里是正常的(不是对端地址)
PROBE_TARGETS = {"1.1.1.1", "8.8.8.8", "223.5.5.5", "114.114.114.114"}


def ip_kind(ip):
    if ip in PROBE_TARGETS:
        return "连通性探测目标"
    o = [int(x) for x in ip.split(".")]
    a, b, c = o[0], o[1], o[2]
    if (a, b, c) in {(192, 0, 2), (198, 51, 100), (203, 0, 113)}:
        return "RFC5737 文档样例"
    if a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168):
        return "RFC1918 内网"
    if a in (0, 127):
        return "本机/无效"
    return None


bad_ip = []
for fn in ["install-ipsec.sh", "swanctl.conf.tpl", "swanctl-responder.conf.tpl", "peer-example.conf"]:
    for m in IPV4.finditer(read(os.path.join(IPSEC, fn))):
        if ip_kind(m.group(1)) is None:
            bad_ip.append("%s: %s" % (fn, m.group(1)))
check("没有硬编码的公网 IP", not bad_ip, str(bad_ip[:5]))
check("模板里只有占位符, 一个 IP 都没有", not IPV4.search(tpl), str(IPV4.findall(tpl)[:3]))

print("== 5b. 安装脚本支持三种角色 MODE=initiator|responder|both ==")
check("MODE 默认 initiator", 'MODE="initiator"' in inst)
check("MODE 取值白名单", "initiator|responder|both" in inst)
check("非法 MODE 直接报错退出", "MODE 只能是 initiator|responder|both" in inst)
check("initiator 模式才要求 REMOTE_GW", "MODE=initiator 需要 REMOTE_GW" in inst)
check("both 模式也要 REMOTE_GW", "MODE=both 需要 REMOTE_GW" in inst)
check("responder 写 gateway-responder.conf", "gateway-responder.conf" in inst)
check("引用了响应方模板", "swanctl-responder.conf.tpl" in inst)
check("切角色清掉旧发起方配置", 'rm -f "$f_init"' in inst)
check("切角色清掉旧响应方配置", 'rm -f "$f_resp"' in inst)
check("REMOTE_ID=%any 时不写通配 PSK 行", '[ "$REMOTE_ID" != "%any" ]' in inst)
check("summary 按角色给下一步", "MODE=$MODE" in inst and "响应方在等对端发起" in inst)
check("dry-run 也要清旧配置(用 run 包一层)", 'run rm -f "$f_resp"' in inst)

print("== 6. 没提交任何真 PSK ==")
check("仓库里没有真实 psk.txt",
      not os.path.exists(os.path.join(IPSEC, "psk.txt")))
ex = read(os.path.join(IPSEC, "psk.txt.example"))
check("psk 样例用 CHANGE_ME", "CHANGE_ME_STRONG_PSK" in ex)
# 扫描所有 ipsec 交付物 + gateway 代码, 找形如 PSK "<32位以上随机串>" 的真密钥
SECRET = re.compile(r'PSK\s+"(?![A-Z_]{6,})([A-Za-z0-9+/=!@#$%^&*._-]{16,})"')
hits = []
for fn in sorted(os.listdir(IPSEC)):
    p = os.path.join(IPSEC, fn)
    if os.path.isfile(p):
        for m in SECRET.finditer(read(p)):
            hits.append("%s: %s..." % (fn, m.group(1)[:6]))
check("交付物里没有真密钥字面量", not hits, str(hits))

print("== 7. shell 脚本: 换行/编码/shebang/引号/块配对 ==")


def strip_quoted(text):
    """把引号内内容和注释抹成空格(保留结构), 返回(剩余文本, 引号错误列表)。"""
    errs = []
    out = []
    i = 0
    in_s = in_d = False
    at_word_start = True
    while i < len(text):
        c = text[i]
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if in_s:
            if c == "'":
                in_s = False
            out.append(" ")
        elif in_d:
            if c == "\\" and nxt:
                out.append("  ")
                i += 1
            elif c == '"':
                in_d = False
                out.append(" ")
            else:
                out.append(" ")
        elif c == "\\" and nxt:
            out.append("  ")
            i += 1
        elif c == "'":
            in_s = True
            out.append(" ")
        elif c == '"':
            in_d = True
            out.append(" ")
        elif c == "#" and at_word_start:
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        else:
            out.append(c)
        if c == "\n" or c in " \t;|&(":
            at_word_start = True
        else:
            at_word_start = False
        i += 1
    if in_s:
        errs.append("单引号未闭合")
    if in_d:
        errs.append("双引号未闭合")
    return "".join(out), errs


def strip_heredoc_shell(text):
    """去掉 heredoc 正文(内嵌 python/配置), 只留 shell 骨架。"""
    out = []
    term = None
    for line in text.split("\n"):
        if term is not None:
            if line.strip() == term:
                term = None
            out.append("")
            continue
        m = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", line)
        if m:
            term = m.group(1)
        out.append(line)
    return "\n".join(out)

SHELLS = ["install-ipsec.sh", "ipsec_status.sh", "board_p0.sh", "gen-certs.sh",
          "collect-modules.sh", "auth-matrix.sh", "build-aka-provider.sh",
          os.path.join("..", "install.sh")]
for fn in SHELLS:
    p = os.path.join(IPSEC, fn)
    raw = read(p)
    label = os.path.basename(fn)
    check("%s 是 LF 换行" % label, "\r\n" not in raw and "\r" not in raw,
          "CR 会变成 ^M 报错")
    check("%s 没有 BOM" % label, not raw.startswith("\ufeff"))
    check("%s 有 shebang" % label, raw.startswith("#!"))
    body, qerrs = strip_quoted(raw)
    check("%s 引号成对" % label, not qerrs, str(qerrs))
    # 配对统计前先剥 heredoc：内嵌 python/desktop 文本会污染关键字计数
    shell_body, _ = strip_quoted(strip_heredoc_shell(raw))
    words = re.findall(r"\b(if|fi|do|done|case|esac)\b", shell_body)
    pairs = [("if", "fi"), ("do", "done"), ("case", "esac")]
    for op, cl in pairs:
        n_open = words.count(op)
        n_close = words.count(cl)
        check("%s %s/%s 配对" % (label, op, cl), n_open == n_close,
              "%s=%d %s=%d" % (op, n_open, cl, n_close))

print("   注: 本机没有真 bash(which bash -> flash-sh, 不支持 -n;system32\\bash.exe 是 WSL 存根且无发行版),")
print("       权威语法检查在板子上: bash -n install-ipsec.sh ipsec_status.sh —— P0 表记为待上板项。")

print("== 7b. 板端 P0 脚本覆盖了该查的项 ==")
bp = read(os.path.join(IPSEC, "board_p0.sh"))
for m in ["esp4", "ah4", "authenc", "seqiv", "xcbc", "iptable_filter"]:
    check("board_p0 会加载/检查模块 %s" % m, m in bp)
for key, why in [("vermagic", "模块与内核匹配"),
                 ("ip_forward", "转发"),
                 ("rp_filter", "IPsec 必需"),
                 ("RETURN", "nat 豁免规则"),
                 ("gateway-uplink", "三服务回归"),
                 ("INSTALLED", "CHILD_SA 状态"),
                 ("gateway/rk3588/telemetry", "遥测 vpn 字段"),
                 ("gateway-responder", "响应方配置文件"),
                 ("ss -lun", "UDP 500/4500 监听"),
                 (":500", "IKE 端口"),
                 (":4500", "NAT-T 端口"),
                 ("MODE=both", "双向模式提示")]:
    check("board_p0 检查 %s (%s)" % (key, why), key in bp)
check("board_p0 有汇总计数", "PASS=%d" in bp)
check("board_p0 会按 conf.d 判角色", "MODE=both" in bp and "gateway-responder.conf" in bp)
# 实测踩到的假阳性: 模板注释里也写着 start_action = none, 不剥注释就会"注释对、配置错也 PASS"
check("board_p0 判配置前剥注释(cfgbody)", "cfgbody()" in bp and "s/#.*//" in bp)
check("board_p0 响应方检查都走 cfgbody",
      bp.count('cfgbody "$f" | grep') >= 5, "实际 %d 处" % bp.count('cfgbody "$f" | grep'))
# 实测踩到的第二个坑: ss -lun 的本地地址是第 4 列, 取第 5 列会永远判"没在听"
check("board_p0 端口取 ss 第 4 列", "awk '{print $4}'" in bp)
check("board_p0 不靠行号跳表头", "NR>1 {print $4}" not in bp)

print("== 7c. 体检脚本也会报角色 ==")
st = read(os.path.join(IPSEC, "ipsec_status.sh"))
check("ipsec_status 读两个配置文件", "gateway.conf" in st and "gateway-responder.conf" in st)
check("ipsec_status 打印角色", "角色(MODE)" in st)
check("ipsec_status 响应方时看 UDP 端口", "UDP 500/4500" in st)

print("== 7d. 多认证: 证书 / EAP-AKA / EAP 服务端模板 ==")


def render_tpl_file(fn, mapping):
    t = read(os.path.join(IPSEC, fn))
    for k, v in mapping.items():
        t = t.replace("@%s@" % k, v)
    return t, re.findall(r"@[A-Z_]+@", t)


cert_map = {"CONN_NAME": "gateway-cert", "REMOTE_ADDRS": "203.0.113.9",
            "START_ACTION": "trap", "CLOSE_ACTION": "trap",
            "LOCAL_NET": "192.168.10.0/24", "REMOTE_NET": "192.168.20.0/24",
            "LOCAL_ID": "gateway@atk", "REMOTE_ID": "peer@plant",
            "LOCAL_CERT": "/etc/swanctl/x509/gateway.pem",
            "CA_CERT": "/etc/swanctl/x509ca/ca.pem",
            "POOL_ADDRS": "10.99.0.2-10.99.0.254", "POOL_CIDR": "10.99.0.0/24",
            "IKE_PROPOSALS": "aes256gcm16-prfsha256-ecp256",
            "ESP_PROPOSALS": "aes256gcm16-ecp256"}
ctpl = read(os.path.join(IPSEC, "swanctl-cert.conf.tpl"))
for p in ["CONN_NAME", "REMOTE_ADDRS", "START_ACTION", "CLOSE_ACTION",
          "LOCAL_CERT", "CA_CERT", "LOCAL_ID", "REMOTE_ID"]:
    check("证书模板含 @%s@" % p, ("@%s@" % p) in ctpl)
crend, cleft = render_tpl_file("swanctl-cert.conf.tpl", cert_map)
check("证书模板渲染后无残留", not cleft, str(cleft))
check("证书模板 local.auth = pubkey", re.search(r"auth\s*=\s*pubkey", crend) is not None)
check("证书模板带本端证书", "certs = /etc/swanctl/x509/gateway.pem" in crend)
check("证书模板带 CA 校验", "cacerts = /etc/swanctl/x509ca/ca.pem" in crend)
check("证书模板 unique = replace", re.search(r"unique\s*=\s*replace", crend) is not None)
check("证书模板也用 AEAD", "aes256gcm16-ecp256" in crend)

aka_map = {"EAP_ID": "460001234567890", "CA_CERT": "/etc/swanctl/x509ca/ca.pem",
           "REMOTE_ID": "peer@plant", "REMOTE_GW": "203.0.113.9",
           "LOCAL_ID": "gateway@atk",
           "LOCAL_NET": "192.168.10.0/24", "REMOTE_NET": "192.168.20.0/24",
           "IKE_PROPOSALS": "aes128-sha1-modp1024", "ESP_PROPOSALS": "aes128-sha1-modp1024"}
arend, aleft = render_tpl_file("swanctl-eap-aka.conf.tpl", aka_map)
check("EAP-AKA 模板渲染后无残留", not aleft, str(aleft))
check("EAP-AKA local.auth = eap-aka", re.search(r"auth\s*=\s*eap-aka", arend) is not None)
check("EAP-AKA 带 eap_id", "eap_id = 460001234567890" in arend)
check("EAP-AKA 仍校验服务端证书(cacerts)", "cacerts" in arend)
check("EAP-AKA 对端地址来自 @REMOTE_GW@", "remote_addrs = 203.0.113.9" in arend)
check("EAP-AKA IKE 算法可配置", "proposals = aes128-sha1-modp1024" in arend)
check("EAP-AKA ESP 算法可配置", "esp_proposals = aes128-sha1-modp1024" in arend)

srv_map = {"POOL_ADDRS": "10.99.0.2-10.99.0.254", "POOL_CIDR": "10.99.0.0/24",
           "LOCAL_CERT": "/etc/swanctl/x509/gateway.pem",
           "LOCAL_ID": "gateway@atk", "CA_CERT": "/etc/swanctl/x509ca/ca.pem",
           "LOCAL_NET": "192.168.10.0/24"}
srend, sleft = render_tpl_file("swanctl-eap-server.conf.tpl", srv_map)
check("EAP 服务端模板渲染后无残留", not sleft, str(sleft))
check("EAP 服务端 remote.auth = eap-radius", re.search(r"auth\s*=\s*eap-radius", srend) is not None)
check("EAP 服务端 remote_addrs = %any", re.search(r"remote_addrs\s*=\s*%any", srend) is not None)
check("EAP 服务端有虚拟 IP 池并绑定到连接",
      "pools {" in srend and "addrs = 10.99.0.2-10.99.0.254" in srend
      and re.search(r"^\s*pools\s*=\s*vpn-pool", srend, re.M) is not None)
check("EAP 服务端 start_action = none", re.search(r"start_action\s*=\s*none", srend) is not None)
sbody = "\n".join(l.split("#")[0] for l in srend.splitlines())
srv_tpl = read(os.path.join(IPSEC, "swanctl-eap-server.conf.tpl"))
check("EAP 服务端 remote_ts 覆盖池网段且来自占位符(缺陷#15)",
      re.search(r"remote_ts\s*=\s*10\.99\.0\.0/24", sbody) is not None
      and "@POOL_CIDR@" in srv_tpl)
check("EAP 服务端 local_ts 是本端 LAN", re.search(r"local_ts\s*=\s*192\.168\.10\.0/24", srend) is not None)

print("== 7e. 安装脚本的认证分支 ==")
check("AUTH 默认 psk",
      re.search(r'if \[ -z "\$AUTH" \];\s+then AUTH="psk"; fi', inst) is not None)
check("AUTH 白名单六选一", "psk|cert|eap-aka|eap-tls|eap-mschapv2|eap-radius" in inst)
check("非法 AUTH 报错退出", "AUTH 只能是 psk|cert|eap-aka|eap-tls|eap-mschapv2|eap-radius" in inst)
check("新增认证也强制发起方", "eap-mschapv2 只能配 MODE=initiator" in inst or "只能配 MODE=initiator" in inst)
check("eap-tls 空 EAP_ID 回退 LOCAL_ID", 'EAP_ID="$LOCAL_ID"' in inst)
check("eap-aka 只允许发起方", "AUTH=eap-aka 只能配 MODE=initiator" in inst)
check("eap-radius 只允许服务端", "AUTH=eap-radius 只能配 MODE=responder|both" in inst)
check("写明 FreeRADIUS 没有 rlm_eap_aka", "rlm_eap_aka" in inst)
check("有 render_file 通用渲染器", "render_file()" in inst)
check("render_file 用 sed -f(避开数组与插值)", ".sed" in inst and "sed -f" in inst)
check("install-ipsec 支持 IKE/ESP 算法覆盖",
      "IKE_PROPOSALS=" in inst and "ESP_PROPOSALS=" in inst)
check("install-ipsec 拒绝非法算法串",
      "IKE_PROPOSALS$ESP_PROPOSALS" in inst and "只允许小写字母、数字、连字符和逗号" in inst)
check("非 psk 装 libcharon-extra-plugins", "libcharon-extra-plugins" in inst)
check("有 check_auth_env", "check_auth_env()" in inst)
check("支持软 SIM 目录", "SOFT_SIM_DIR" in inst)
check("写 99-gateway-auth.conf", "99-gateway-auth.conf" in inst)
check("eap-aka 打开插件", "eap-aka {" in inst and "load = yes" in inst)
check("eap-radius 写 servers/address", "servers {" in inst and "address = $RADIUS_SERVER" in inst)
check("radius 配置 chmod 600", 'chmod 600 "$c"' in inst)
check("证书认证渲染本端与响应方两份",
      "swanctl-cert.conf.tpl" in inst and '"$f_certr"' in inst)
check("EAP 服务端渲染", "swanctl-eap-server.conf.tpl" in inst)
check("EAP-AKA 渲染", "swanctl-eap-aka.conf.tpl" in inst)
check("切认证清旧 psk 配置", 'run rm -f "$f"' in inst)
check("切认证清旧 EAP-AKA 配置", "清掉旧 EAP-AKA 配置" in inst)
check("切认证清旧 EAP 服务端配置", "清掉旧 EAP 服务端配置" in inst)

print("== 7f. 证书生成脚本 ==")
gc = read(os.path.join(IPSEC, "gen-certs.sh"))
check("gen-certs 有 FORCE 保护", "FORCE=" in gc and "不覆盖" in gc)
check("gen-certs 生成 CA 用 4096", "4096" in gc)
check("gen-certs SAN 写 DNS+email", "subjectAltName" in gc)
check("gen-certs 私钥 chmod 600", 'chmod 600 "$key"' in gc)
check("gen-certs 校验证书/私钥匹配", "modulus" in gc)
check("gen-certs 装 CA 到 x509ca", "x509ca/ca.pem" in gc)
check("gen-certs 用 sha256 签名", "-sha256" in gc and "openssl" in gc)

print("== 7g. board_p0 的认证体检段 ==")
for key, why in [("== I. 认证方式体检", "I 段存在"),
                 ("AUTH_LIST", "能识别多种认证并存"),
                 ("同时存在多种认证配置", "并存告警"),
                 ("eap-sim-pcsc", "USIM 后端检测"),
                 ("*3gpp*", "软 SIM 后端检测"),
                 ("软 SIM 目录权限 700", "软 SIM 权限"),
                 ("99-gateway-auth.conf", "RADIUS 配置体检"),
                 ("nc -zu", "RADIUS 可达性"),
                 ("gateway-eap-aka.conf", "EAP-AKA 配置体检"),
                 ("gateway-cert.conf", "证书配置体检"),
                 ("gateway-eap.conf", "EAP 服务端配置体检")]:
    check("board_p0 有 %s (%s)" % (key, why), key in bp)
check("board_p0 定了 info()", "info() {" in bp)
check("board_p0 psk 段只在 AUTH=psk 时跑", 'if [ "$AUTH" = "psk" ]; then' in bp)
check("board_p0 的 D2 认 EAP 服务端 connection", "gateway-eap" in bp)

print("== 7h. 内核模块落地: 收集/打包/开机自加载 ==")
cm = read(os.path.join(IPSEC, "collect-modules.sh"))
for m in ["esp4", "ah4", "esp6", "ah6", "authenc", "authencesn", "seqiv",
          "xcbc", "geniv", "echainiv", "xt_esp", "iptable_filter"]:
    check("collect-modules 收 %s.ko" % m, ("%s.ko" % m) in cm)
check("collect-modules 逐个查 vermagic", "modinfo -F vermagic" in cm)
check("collect-modules 模块版本必须一致", "vermagic 不一致" in cm)
check("collect-modules 版本不符拒绝安装", "invalid module format, 不要装" in cm)
check("collect-modules 缺 .ko 就退出", "缺这些 .ko" in cm)
check("collect-modules 扁平打包", 'tar czf "$TARBALL" -C "$OUT" .' in cm)
check("collect-modules 出 sha256", 'sha256sum "$(basename "$TARBALL")"' in cm)
check("collect-modules 出 manifest", "manifest.txt" in cm)
check("install 写 modules-load.d", "/etc/modules-load.d/ipsec.conf" in inst)
check("install 只登记 extra 里存在的 .ko", '"$MOD_DIR/$mm.ko"' in inst)
check("install 用 printf %b 落盘", "printf '%b' \"$want\"" in inst)
check("install 自加载文件 644", 'chmod 644 "$mld"' in inst)
check("install 先写自加载再判 esp4",
      inst.index("modules-load.d") < inst.index("if ! lsmod | grep -q '^esp4'"))
check("install dry-run 不落盘", 'echo "  [dry]  write $mld' in inst)
check("board_p0 查 modules-load.d", "MLD=/etc/modules-load.d/ipsec.conf" in bp)
check("board_p0 逐项比对 9 个模块", 'grep -qx "$m" "$MLD"' in bp and "9 项" in bp)
check("board_p0 缺模块指向 P0-23", "P0-23 会不过" in bp)

print("== 8. 所有 python 可编译 ==")
# cfile 用临时文件: Windows 上 os.devnull("nul") 会让 py_compile 报 FileExistsError
TMP_PYC = os.path.join(tempfile.gettempdir(), "gw_ipsec_pyc_check.pyc")
for fn in sorted(os.listdir(GW)):
    if fn.endswith(".py"):
        try:
            py_compile.compile(os.path.join(GW, fn), doraise=True, cfile=TMP_PYC)
            check("%s 编译通过" % fn, True)
        except py_compile.PyCompileError as e:
            check("%s 编译通过" % fn, False, str(e)[:120])

print("== 9. control_service 真的把 vpn 塞进 telemetry ==")
cs = read(os.path.join(GW, "control_service.py"))
check("import 了 read_vpn_status", "read_vpn_status" in cs)
check("有节流缓存", "_vpn_cache" in cs and "status_interval" in cs)
check("payload 里加了 vpn", 'payload["vpn"] = vpn' in cs)
check("disabled 时不加字段", "if vpn is not None" in cs)
print("== 9b. 遥测里上报认证方式 ==")
vcfg = cfg.get("vpn") or {}
check("vpn.auth 存在", "auth" in vcfg, repr(vcfg.get("auth")))
check("vpn.auth 取值合法(payload 字段不会乱)",
      str(vcfg.get("auth")) in {"psk", "cert", "eap-aka", "eap-radius"},
      str(vcfg.get("auth")))
check("payload 里塞了 auth", 'snap["auth"]' in cs and 'VPN_CFG.get("auth")' in cs)
check("auth 缺省回退 psk", '"psk"' in cs)

print("== 10. sysctl 参数齐全 ==")
sysctl = read(os.path.join(IPSEC, "sysctl-ipsec.conf"))
for k in ["net.ipv4.ip_forward = 1", "net.ipv4.conf.all.rp_filter = 2",
          "net.ipv4.conf.default.rp_filter = 2"]:
    check("sysctl 含 %s" % k, k in sysctl)
check("sysctl 关了 accept_redirects", "accept_redirects = 0" in sysctl)

print("== 11. 认证能力矩阵 auth-matrix.sh ==")
am = read(os.path.join(IPSEC, "auth-matrix.sh"))
for a in ["psk", "cert", "eap-aka", "eap-tls", "eap-mschapv2", "eap-radius"]:
    check("矩阵覆盖 %s" % a, a in am)
check("矩阵有 READY/MISSING/NEED-CRED 三态", all(k in am for k in ["READY", "MISSING", "NEED-CRED"]))
check("矩阵支持 --json", "--json" in am)
check("矩阵不执行装包/起服务(只提示命令)",
      re.search(r"^\s*(sudo\s+)?(apt-get|systemctl)\s+(install|start|restart|enable)", am, re.M) is None
      and "systemctl is-active" in am)
check("矩阵查 SIM provider", "3gpp" in am and "eap-sim-pcsc" in am)
check("矩阵参数错退出 2", "exit 2" in am)

print("== 12. 源码编 SIM provider: build-aka-provider.sh ==")
bld = read(os.path.join(IPSEC, "build-aka-provider.sh"))
check("configure 打开 eap-aka-3gpp", "--enable-eap-aka-3gpp" in bld)
check("configure 打开 eap-mschapv2", "--enable-eap-mschapv2" in bld)
check("先校验 strongSwan 版本一致", "SWAN_VER" in bld and "FORCE" in bld)
check("装编译依赖", "build-essential" in bld and "libssl-dev" in bld)
check("产物拷到插件目录", "PLUG_DIR" in bld)
check("写插件开关 90-eap-aka-3gpp.conf", "90-eap-aka-3gpp.conf" in bld)
check("支持 DRY_RUN", "DRY_RUN" in bld)
check("支持离线 tarball", "SRC_TARBALL" in bld)

print("== 13. 新认证模板: EAP-TLS / MSCHAPv2 ==")
tl_map = dict(aka_map)
tl_map["LOCAL_CERT"] = "/etc/swanctl/x509/gateway.pem"
tpl_tls = read(os.path.join(IPSEC, "swanctl-eap-tls.conf.tpl"))
for p in ["EAP_ID", "REMOTE_GW", "CA_CERT", "REMOTE_ID", "LOCAL_NET", "REMOTE_NET", "LOCAL_CERT"]:
    check("EAP-TLS 模板含 @%s@" % p, ("@%s@" % p) in tpl_tls)
trend, tleft = render_tpl_file("swanctl-eap-tls.conf.tpl", tl_map)
check("EAP-TLS 渲染后无残留", not tleft, str(tleft))
check("EAP-TLS local.auth = eap-tls", re.search(r"auth\s*=\s*eap-tls", trend) is not None)
check("EAP-TLS 带客户端证书 certs",
      re.search(r"certs\s+=\s*/etc/swanctl/x509/gateway\.pem", trend) is not None)
check("EAP-TLS 带 eap_id", "eap_id = 460001234567890" in trend)
check("EAP-TLS 用 AEAD", "aes256gcm16-ecp256" in trend)

mpl = read(os.path.join(IPSEC, "swanctl-eap-mschapv2.conf.tpl"))
for p in ["EAP_ID", "REMOTE_GW", "CA_CERT", "REMOTE_ID", "LOCAL_NET", "REMOTE_NET"]:
    check("MSCHAPv2 模板含 @%s@" % p, ("@%s@" % p) in mpl)
mrend, mleft = render_tpl_file("swanctl-eap-mschapv2.conf.tpl", tl_map)
check("MSCHAPv2 渲染后无残留", not mleft, str(mleft))
check("MSCHAPv2 local.auth = eap-mschapv2",
      re.search(r"auth\s*=\s*eap-mschapv2", mrend) is not None)
mbody = "\n".join(l.split("#")[0] for l in mrend.splitlines())
check("MSCHAPv2 不写客户端证书(免证书)",
      re.search(r"^\s*certs\s*=", mbody, re.M) is None)
check("MSCHAPv2 仍校验服务端 CA", "cacerts" in mbody)
check("MSCHAPv2 带 eap_id", "eap_id = 460001234567890" in mrend)

print("== 14. install-ipsec.sh 的软 SIM 与密码凭据 ==")
check("有 AKA_IMSI/AKA_K/AKA_OPC", all(k in inst for k in ["AKA_IMSI", "AKA_K", "AKA_OPC"]))
check("有 EAP_PASSWORD", "EAP_PASSWORD" in inst)
check("写 gateway-eap-aka-secrets.conf", "gateway-eap-aka-secrets.conf" in inst)
check("写 gateway-eap-mschapv2-secrets.conf", "gateway-eap-mschapv2-secrets.conf" in inst)
check("IMSI 校验 14~16 位", "14~16" in inst)
check("K/OPc 校验 32 位 hex", "32 位" in inst)
check("密码含双引号直接拒绝", "双引号" in inst)
check("secrets 文件 chmod 600", 'chmod 600 "$sec"' in inst)
check("缺 provider 直接 die 并指路 build-aka-provider.sh",
      "没有 SIM 提供者" in inst and "build-aka-provider.sh" in inst)
check("eap-tls 缺 eap_id 回退 LOCAL_ID", 'EAP_ID="$LOCAL_ID"' in inst)
check("SWAN_DIR 可被环境覆盖(测试用)", '[ -n "$SWAN_DIR" ]' in inst)

print("== 15. board_p0 K 段 + 六种认证分支 ==")
for a in ["eap-tls", "eap-mschapv2"]:
    check("board_p0 支持认证 %s" % a, ("  %s)" % a) in bp)
check("board_p0 有 K 段凭据体检", "K. 凭据" in bp)
check("board_p0 校验 secret hex 长度", "KLEN" in bp and "64) ok" in bp)
check("board_p0 校验 secrets id 与 eap_id 一致", "secrets 的 id 与 eap_id 一致" in bp)
check("board_p0 查 3gpp 插件是否被 charon 打开", "charon 已打开 eap-aka-3gpp" in bp)
check("board_p0 调 aka_secrets_check.py 复核", "aka_secrets_check.py" in bp)
check("board_p0 查 EAP-TLS 证书 CN 与 eap_id", "证书 CN 与 eap_id 一致" in bp)
check("board_p0 查 mschapv2 凭据文件", "gateway-eap-mschapv2-secrets.conf" in bp)

print("== 16. aka_secrets_check.py 真的能跑 ==")
import subprocess
CHK = os.path.join(ROOT, "tools", "aka_secrets_check.py")
r = subprocess.run([sys.executable, CHK, "--selftest"], capture_output=True)
check("AES/OPc 公开向量自证通过", r.returncode == 0,
      r.stdout.decode("utf-8", "replace").strip().replace("\n", " ")[:90])
r2 = subprocess.run([sys.executable, CHK, "--opc",
                     "465b5ce8b199b49faa5f0a2ee238a6bc",
                     "cdc202d5123e20f62b6d676ac72cb318"], capture_output=True)
check("--opc 算出 TS 35.208 的 OPc",
      r2.stdout.decode().strip() == "cd63cb71954a9f4e48a5994e37a02baf",
      r2.stdout.decode().strip())
tmpd = os.path.join(tempfile.gettempdir(), "gw-ipsec-" + os.urandom(4).hex())
os.makedirs(tmpd, exist_ok=True)
os.makedirs(os.path.join(tmpd, "conf.d"))
sec = os.path.join(tmpd, "conf.d", "gateway-eap-aka-secrets.conf")
conn = os.path.join(tmpd, "conf.d", "gateway-eap-aka.conf")
GOOD_SEC = 'secrets {\n    eap-460001234567890 {\n        id = 460001234567890\n        secret = 0x465b5ce8b199b49faa5f0a2ee238a6bccd63cb71954a9f4e48a5994e37a02baf\n    }\n}\n'
CONN_T = 'connections {\n    gateway-eap-aka {\n        local {\n            auth = eap-aka\n            eap_id = %s\n        }\n    }\n}\n'
with open(sec, "w", encoding="utf-8") as f:
    f.write(GOOD_SEC)
with open(conn, "w", encoding="utf-8") as f:
    f.write(CONN_T % "460001234567890")
r3 = subprocess.run([sys.executable, CHK, "--check", "--dir", tmpd], capture_output=True)
check("--check 正确配置时通过", r3.returncode == 0,
      r3.stdout.decode("utf-8", "replace").strip().replace("\n", " ")[-70:])
with open(conn, "w", encoding="utf-8") as f:
    f.write(CONN_T % "4600012345678900")
r4 = subprocess.run([sys.executable, CHK, "--check", "--dir", tmpd], capture_output=True)
check("--check 抓出 eap_id 与 secrets 不一致", r4.returncode == 1)
with open(conn, "w", encoding="utf-8") as f:
    f.write(CONN_T % "460001234567890")
with open(sec, "w", encoding="utf-8") as f:
    f.write('secrets {\n    eap-460001234567890 {\n        id = 460001234567890\n        secret = 0xdeadbeef\n    }\n}\n')
r5 = subprocess.run([sys.executable, CHK, "--check", "--dir", tmpd], capture_output=True)
check("--check 抓出 secret 长度非法", r5.returncode == 1)
r6 = subprocess.run([sys.executable, CHK, "--gen"], capture_output=True)
gout = r6.stdout.decode("utf-8", "replace")
check("--gen 造出 K/OP 与 OPc", r6.returncode == 0 and "OPc" in gout and "K    :" in gout)

print("== 17. 镜像固化交付物(project/gateway/image + install.sh IMAGE_ROOT) ==")
import json

IMG = os.path.join(GW, "image")
FILES_IMG = ["bake-rootfs.sh", "preflight.sh", "provision.sh", "netcfg.sh",
             "manifest.json", "packages.list", "wheels.txt", "bake.env.example"]
for f in FILES_IMG:
    p = os.path.join(IMG, f)
    check("image/%s 存在" % f, os.path.isfile(p), "缺文件" if not os.path.isfile(p) else "")

bake = read(os.path.join(IMG, "bake-rootfs.sh"))
pref = read(os.path.join(IMG, "preflight.sh"))
prov = read(os.path.join(IMG, "provision.sh"))
netc = read(os.path.join(IMG, "netcfg.sh"))
mani = json.loads(read(os.path.join(IMG, "manifest.json")))

check("bake 覆盖 P0~P9+PACK 十个阶段",
      all(("stage_p%d" % i) in bake for i in range(10)) and "stage_pack" in bake)
check("bake 有备份与回滚", ".bake-backup" in bake and "restore.sh" in bake and "--rollback" in bake)
check("bake 支持 --dry-run / --stages / --no-pack",
      "--dry-run" in bake and "--stages" in bake and "--no-pack" in bake)
check("bake 用 proot 而不是 debootstrap", "proot" in bake and "debootstrap" not in bake)
check("bake 调 mk-image.sh 与 build.sh updateimg",
      "mk-image.sh" in bake and "build.sh updateimg" in bake)
check("bake 打包前跑 preflight 且 FAIL 就不打包",
      "preflight.sh" in bake and "preflight 有 FAIL" in bake)
check("bake 装包走 --print-uris + 宿主 curl(绕开容器 apt 网络)",
      "--print-uris" in bake and "curl -fsSL" in bake)
check("bake 清理 qemu 与 policy-rc.d", "qemu-aarch64-static" in bake and "policy-rc.d" in bake)
check("bake 写 image-release 出厂身份证", "image-release" in bake and "image_version=" in bake
      and "opt/gateway/VERSION" in bake and "IMAGE_VERSION_ENV" in bake)
check("bake 解包 wheel 到 /opt/gateway/vendor", "zipfile -e" in bake and "gateway/vendor" in bake)
check("bake 固化 WiFi 与 wpa_supplicant", "wpa_supplicant" in bake and "network={" in bake)
check("bake 固化 iptables 规则(含 NAT 豁免与 MASQUERADE)",
      "rules.v4" in bake and "-j MASQUERADE" in bake and "-j RETURN" in bake)
check("bake 固化关屏策略", "idle-delay" in bake)
check("bake 会 enable 五个 gateway unit",
      all(("gateway-" + n) in bake for n in ["control", "uplink", "detect", "provision", "netcfg"]))

check("preflight 解析 manifest.json", "json.load" in pref and "manifest" in pref)
check("preflight 逐条核对 apt 包", "install ok installed" in pref)
check("preflight 校验 .ko vermagic", "vermagic" in pref)
check("preflight 校验 plugins 是 aarch64", "b700" in pref)
check("preflight 查 unit 是否 enable",
      "multi-user.target.wants" in pref and "timers.target.wants" in pref
      and "*.service|*.timer" in pref)
check("preflight 查镜像卫生(qemu/policy-rc.d/device.json/psk)",
      "qemu-aarch64-static" in pref and "policy-rc.d" in pref
      and "device.json" in pref and "psk.txt" in pref)
check("preflight 查 CRLF", "CRLF" in pref)
check("preflight 有 FAIL 时 exit 1", "exit 1" in pref and "N_FAIL" in pref)

apt = set(mani.get("apt_packages") or [])
check("manifest apt 包 20 个", len(apt) == 20, str(len(apt)))
check("manifest apt 含 MySQL/字体/Python/相机依赖",
      {"mysql-server", "python3-pymysql", "python3-cryptography",
       "fonts-wqy-zenhei", "python3-opencv", "v4l-utils",
       "python3-serial", "netcat-openbsd"}.issubset(apt))
check("manifest 内核模块 12 个", len(mani.get("kernel_modules") or []) == 12,
      str(len(mani.get("kernel_modules") or [])))
check("manifest modules_load 是 kernel_modules 的子集",
      set(mani.get("modules_load") or []).issubset(set(mani.get("kernel_modules") or [])))
check("manifest 含 esp4/authenc/seqiv/xcbc",
      {"esp4", "authenc", "seqiv", "xcbc"}.issubset(set(mani.get("kernel_modules") or [])))
check("manifest 插件含 eap-aka-3gpp / eap-mschapv2",
      any("eap-aka-3gpp" in x for x in mani.get("ipsec_plugins") or [])
      and any("eap-mschapv2" in x for x in mani.get("ipsec_plugins") or []))
units = set(mani.get("systemd_units") or [])
check("manifest systemd_units 19 个", len(units) == 19, str(len(units)))
check("manifest 含 gateway-web/采集服务与全部定时器",
      {"gateway-web.service", "gateway-db-init.service",
       "gateway-mqtt-ingest.service", "gateway-modbus-slave.service",
       "gateway-opcua.service", "gateway-logrotate.service",
       "gateway-db-maintenance.timer", "gateway-db-backup.timer",
       "gateway-watchdog.timer", "gateway-logrotate.timer",
       "gateway-backup.timer"}.issubset(units))
keys = set(mani.get("release_keys") or [])
check("manifest release_keys 9 个", len(keys) == 9, str(len(keys)))
check("manifest release_keys 含 mysql_version", "mysql_version" in keys)
check("manifest gateway_files 含 hmi_pin.py/相机/OTA 模块",
      {"hmi_pin.py", "camera.py", "mqtt_cmd_service.py",
       "webui/ota.py"}.issubset(set(mani.get("gateway_files") or [])))
check("manifest gateway_files 含 health_monitor.py",
      "health_monitor.py" in (mani.get("gateway_files") or []))
check("manifest systemd_units 含 gateway-health",
      "gateway-health.service" in units)
check("manifest required_paths 覆盖镜像身份证/OTA 公钥/VERSION/vendor",
      any("image-release" in str(x) for x in mani.get("required_paths") or [])
      and any("ota/ota-pub.pem" in str(x) for x in mani.get("required_paths") or [])
      and any("opt/gateway/VERSION" in str(x) for x in mani.get("required_paths") or [])
      and any("vendor" in str(x) for x in mani.get("required_paths") or []))
check("manifest 声明零密钥(拒绝预置 device.json)",
      any("device.json" in str(x) for x in mani.get("refuse_if_present") or []))
check("packages.list 含 strongswan-swanctl/charon-systemd/相机依赖",
      "strongswan-swanctl" in read(os.path.join(IMG, "packages.list"))
      and "charon-systemd" in read(os.path.join(IMG, "packages.list"))
      and "python3-opencv" in read(os.path.join(IMG, "packages.list"))
      and "v4l-utils" in read(os.path.join(IMG, "packages.list")))
check("wheels.txt 含 pymodbus / paho / rknn3 lite",
      "pymodbus" in read(os.path.join(IMG, "wheels.txt"))
      and "paho" in read(os.path.join(IMG, "wheels.txt"))
      and "rknn3" in read(os.path.join(IMG, "wheels.txt")))
wheels_txt = read(os.path.join(IMG, "wheels.txt"))
ins2 = read(os.path.join(GW, "install.sh"))
wheel_names = [ln.split()[0] for ln in wheels_txt.splitlines()
               if ln.strip() and not ln.lstrip().startswith("#")]
check("wheels.txt 含 OPC UA 完整依赖链(17 个 wheel)",
      len(wheel_names) == 17 and
      all(any(name.startswith(p) for name in wheel_names) for p in (
          "asyncua-", "aiosqlite-", "anyio-", "cryptography-", "cffi-",
          "pycparser-", "python_dateutil-", "six-", "pytz-",
          "sortedcontainers-", "wait_for2-", "typing_extensions-",
          "exceptiongroup-", "idna-")),
      wheel_names)
check("wheels.txt 固定 asyncua/cryptography 版本",
      "asyncua-2.1.0-" in wheels_txt and "cryptography-51.0.1-" in wheels_txt
      and "cp39-abi3" in wheels_txt)
vpkgs = set(mani.get("vendor_packages") or [])
check("manifest vendor_packages 含 17 项(含单文件模块)",
      len(vpkgs) == 17 and
      {"asyncua", "aiosqlite", "anyio", "cryptography", "dateutil", "pytz",
       "sortedcontainers", "wait_for2", "typing_extensions.py", "six.py",
       "cffi", "pycparser"}.issubset(vpkgs), sorted(vpkgs))
check("bake 对缺 wheel / 解包失败改为 die",
      'die "wheel 没找到' in bake and 'die "解包失败' in bake
      and 'warn "wheel 没找到' not in bake)
check("bake 只替换带通配符的 wheel CP 标签(abi3 不替换)",
      "grep -q '\\*'" in bake and "cp39-abi3" in wheels_txt)
check("bake 先解包 vendor 再跑 install.sh",
      bake.index('解包 vendor wheel(python') < bake.index('IMAGE_ROOT=$R bash "$GATEWAY_DIR/install.sh"'))
check("preflight 用 -e 校验 vendor(支持单文件模块)",
      '[ -e "$GW/vendor/$v" ]' in pref)
check("install.sh 镜像模式缺 vendor 硬失败",
      "拒绝继续" in ins2 and "typing_extensions.py" in ins2
      and "wait_for2" in ins2 and "pymodbus" in ins2)
check("install.sh 现场模式固定 asyncua 依赖版本",
      '"asyncua==2.1.0"' in ins2 and '"cryptography==51.0.1"' in ins2
      and '"python-dateutil==2.9.0.post0"' in ins2)
web_app = read(os.path.join(GW, "webui", "app.py"))
web_ota = read(os.path.join(GW, "webui", "ota.py"))
web_js = read(os.path.join(GW, "webui", "static", "app.js"))
check("OTA/HTTP 上限适配多 wheel 包(16MB/24MB/16MB)",
      "MAX_PACKAGE = 16 * 1024 * 1024" in web_ota
      and "MAX_BODY = 24 * 1024 * 1024" in web_app
      and "16 * 1024 * 1024" in web_js and "升级包超过 16 MB" in web_js)
ota_pack = read(os.path.join(ROOT, "tools", "ota_pack.py"))
check("ota_pack 默认携带 vendor 且支持 --no-vendor",
      "--no-vendor" in ota_pack and "_unpack_vendor" in ota_pack
      and "vendor_packages" in ota_pack and "_resolve_wheels" in ota_pack)
test_opcua_src = read(os.path.join(ROOT, "tools", "test_opcua.py"))
check("test_opcua 支持 GW_VENDOR 跑镜像依赖链",
      "GW_VENDOR" in test_opcua_src and "os.environ.get" in test_opcua_src)

check("provision 幂等(device.json 存在就退出)",
      "device.json" in prov and "已存在" in prov)
check("provision 生成 device_id 与 api_token", "device_id" in prov and "api_token" in prov)
check("provision 用 secrets 模块(不是弱随机)", "secrets" in prov)
check("provision 写 600 权限", "600" in prov)
check("netcfg 读 netcfg.conf 并补 LAN 地址", "netcfg.conf" in netc and "LAN_CIDR" in netc)
check("netcfg 幂等加 MASQUERADE(-C 后 -A)", "-C" in netc and "MASQUERADE" in netc)

ins2 = read(os.path.join(GW, "install.sh"))
check("install.sh 支持 IMAGE_ROOT 镜像模式并安装 OTA 公钥",
      "IMAGE_ROOT" in ins2 and "MODE=image" in ins2
      and "image/ota-pub.pem" in ins2 and "ota/ota-pub.pem" in ins2)
check("install.sh 会校验 vendor 依赖", "pymodbus" in ins2 and "vendor" in ins2)
check("install.sh 用临时副本做 py_compile(不污染 /opt)",
      ".check-" in ins2 and "py_compile" in ins2)
check("install.sh 清 __pycache__", "__pycache__" in ins2)
for u in ["control", "uplink", "detect"]:
    ut = read(os.path.join(GW, "systemd", "gateway-%s.service" % u))
    check("gateway-%s 带 vendor PYTHONPATH" % u, "PYTHONPATH=/opt/gateway/vendor" in ut)
pu = read(os.path.join(GW, "systemd", "gateway-provision.service"))
check("provision unit 只在没 device.json 时跑",
      "ConditionPathExists=!" in pu and "device.json" in pu)
check("provision unit 排在三个服务之前",
      "Before=" in pu and "gateway-control.service" in pu)

cfg2 = load_config(os.path.join(GW, "config.yaml"))
check("config.yaml 有 image 段", isinstance(cfg2.get("image"), dict))
check("image.report 是 bool", isinstance((cfg2.get("image") or {}).get("report"), bool))
check("image.release_file 指向 /etc/gateway/image-release",
      str((cfg2.get("image") or {}).get("release_file")) == "/etc/gateway/image-release")

from common import parse_image_release, read_image_release, image_snapshot  # noqa: E402
pr = parse_image_release("# 注释\nimage_version=v1.0.0-20261208\n\nkeep=a=b\n distro = jammy \n")
check("parse_image_release 跳过注释", "image_version" in pr and len(pr) == 3, str(pr))
check("parse_image_release 只按第一个 = 切", pr.get("keep") == "a=b", str(pr.get("keep")))
check("parse_image_release 去空白", pr.get("distro") == "jammy", str(pr.get("distro")))
check("read_image_release 读不到文件返回 {}", read_image_release("/nonexistent/x") == {})
check("image_snapshot report=false 返回 None",
      image_snapshot({"image": {"report": False}}) is None)
rel_tmp = os.path.join(tempfile.gettempdir(), "gw-ipsec-rel-" + os.urandom(4).hex(), "image-release")
os.makedirs(os.path.dirname(rel_tmp), exist_ok=True)
with open(rel_tmp, "w", encoding="utf-8") as f:
    f.write("image_version=v9-gateway\nkernel_release=6.12.69\n")
check("image_snapshot 能读出镜像身份",
      (image_snapshot({"image": {"release_file": rel_tmp}}) or {}).get("image_version") == "v9-gateway")
cs2 = read(os.path.join(GW, "control_service.py"))
check("control_service 上报 image 字段", 'payload["image"]' in cs2 and "image_snapshot" in cs2)

bp2 = read(os.path.join(IPSEC, "board_p0.sh"))
for probe, name in [
    ("M. 镜像与出厂身份", "M 段存在"),
    ("/etc/gateway/image-release", "查 image-release"),
    ("qemu-aarch64-static", "查 qemu 残留"),
    ("policy-rc.d", "查 policy-rc.d 残留"),
    ("device.json", "查 device.json"),
    ("gateway-provision", "查 gateway unit"),
    ("rules.v4", "查 iptables 规则文件"),
]:
    check("board_p0 %s" % name, probe in bp2)

check("install-ipsec 支持 IMAGE_ROOT 镜像模式",
      "IMAGE_ROOT" in inst and "镜像模式" in inst)
check("install-ipsec 镜像模式跳过装包",
      "镜像模式: strongSwan 等包由 bake-rootfs.sh P3 固化" in inst)
check("install-ipsec 镜像模式不跑 sysctl -w",
      "镜像模式不跑 sysctl -w" in inst)
check("install-ipsec 镜像模式改写 rules.v4",
      "已写入 $rf" in inst)
check("install-ipsec 镜像模式不启服务",
      "镜像模式: 不启服务" in inst)
check("install-ipsec 镜像模式 summary 给下一步",
      "bake-rootfs.sh --env bake.env --stages PACK" in inst)

DOLLAR_BRACE = chr(36) + "{"
for f in ["bake-rootfs.sh", "preflight.sh", "provision.sh", "netcfg.sh"]:
    txt = read(os.path.join(IMG, f))
    check("%s 不含美元花括号展开" % f, DOLLAR_BRACE not in txt)


print("== 17b. image/ 与 install.sh 脚本静态体检 ==")
IMG_SHELLS = [os.path.join(IMG, "bake-rootfs.sh"), os.path.join(IMG, "preflight.sh"),
              os.path.join(IMG, "provision.sh"), os.path.join(IMG, "netcfg.sh"),
              os.path.join(GW, "install.sh"),
              os.path.join(IPSEC, "install-ipsec.sh"),
              os.path.join(IPSEC, "board_p0.sh")]
for p in IMG_SHELLS:
    raw = read(p)
    label = os.path.relpath(p, GW).replace(os.sep, "/")
    check("%s 是 LF 换行" % label, "\r\n" not in raw and "\r" not in raw)
    check("%s 没有 BOM" % label, not raw.startswith("\ufeff"))
    check("%s 有 shebang" % label, raw.startswith("#!"))
    body, qe = strip_quoted(strip_heredoc_shell(raw))
    check("%s 引号成对" % label, not qe, str(qe))
    w = re.findall(r"(?<![=\w])(if|fi|do|done|case|esac)\b", body)
    for op, cl in [("if", "fi"), ("do", "done"), ("case", "esac")]:
        check("%s %s/%s 配对" % (label, op, cl), w.count(op) == w.count(cl),
              "%s=%d %s=%d" % (op, w.count(op), cl, w.count(cl)))

print("== 17c. bake 的阶段是可分开执行的 case 分支 ==")
bake = read(os.path.join(IMG, "bake-rootfs.sh"))
for st in ["P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8", "P9"]:
    check("bake 有 %s 分支" % st, ("    %s) stage_" % st) in bake)
check("bake 有 PACK 分支", "PACK|P10) stage_pack" in bake)
check("bake --stages 能选择阶段", "--stages=" in bake and "ONLY" in bake)
check("bake 有 init_backup", "init_backup" in bake)
check("bake 回滚脚本可重放", "restore.sh" in bake)
check("bake 把 qemu 放进 rootfs 再删", "usr/bin/qemu-aarch64-static" in bake)
check("bake 先 preflight 再打包",
      bake.index('bash "$HERE/preflight.sh" --root') < bake.index("./mk-image.sh\" || die"),
      "preflight 必须在 mk-image 之前")
check("bake 打包前备份旧镜像", ".bak-" in bake)

print("== 17d. preflight 结构 ==")
pf = read(os.path.join(IMG, "preflight.sh"))
check("preflight 有 N_FAIL 计数与 exit 1", "N_FAIL" in pf and "exit 1" in pf)
check("preflight 拒绝 device.json 进镜像", "refuse" in pf and "device.json" in pf)
check("preflight 支持 --json", "--json" in pf)
check("preflight 支持 --root", "--root" in pf)
check("preflight 校验 vermagic", "vermagic" in pf)

print("== 17f. modules.dep.bin 修复(缺陷27/28) ==")
check("bake 写 depmod.d/gateway.conf 且 extra 优先",
      "etc/depmod.d/gateway.conf" in bake and "search extra updates ubuntu built-in" in bake)
check("bake 判据含 .bin 非空与 extra/esp4",
      "MD_BIN" in bake and "extra/esp4" in bake and "dep_bin_has_extra" in bake)
check("bake 手工兜底不再删 .bin, 写 need-depmod marker",
      'rm -f "$MD_BIN"' not in bake and "need-depmod" in bake)
check("preflight 查 modules.dep.bin", "modules.dep.bin" in pf and "extra/esp4" in pf)
check("provision 首启 depmod 自愈", "need-depmod" in prov and "depmod -a" in prov)
unit_netcfg = read(os.path.join(GW, "systemd", "gateway-netcfg.service"))
check("netcfg 在 provision 之后启动", "gateway-provision.service" in unit_netcfg)
check("install-ipsec 写 gateway.conf/拒绝位置参数/vermagic; board_p0 查 .bin",
      "ensure_depmod_conf" in inst and "参数必须用环境变量形式" in inst
      and "vermagic" in inst and "modules.dep.bin" in read(os.path.join(IPSEC, "board_p0.sh")))
check("bake 体积用 stat -L 跟随软链", 'stat -Lc %s "$OLD"' in bake)
check("bake 全量 bake 后回滚提示不谎报", '[ -d "$BK" ]' in bake and "不能 --rollback" in bake)

print("== 17e. 项目文档有镜像固化章节 ==")
doc = read(os.path.join(os.path.dirname(GW), "..", "资料", "RK3588AI智能网关项目搭建和部署（Ubuntu22版）.txt"))
check("文档有镜像固化章节", "镜像固化-rootfs重打update.img" in doc)
for kw in ["bake-rootfs.sh", "--print-uris", "device.json", "refuse_if_present", "A1 烧写新 update.img"]:
    check("文档章节含 %s" % kw, kw in doc)
check("文档记录 660 条断言", "660 条" in doc)
check("文档全 CRLF", (doc.count("\r\n") == doc.count("\n")))

if FAIL:
    print("失败项: " + ", ".join(FAIL))
    sys.exit(1)
print("P0-CONFIG: PASS (%d/%d)" % (len(PASS), len(PASS)))
