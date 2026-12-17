#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""network_apply 单元测试：不碰宿主 /etc、不启动 systemd。"""
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway", "webui"))
import network_apply as NA  # noqa: E402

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
        self.fail_test = False
        self.fail_restore = False

    def __call__(self, cmd, timeout=30):
        self.calls.append(list(cmd))
        if "iptables-restore" in cmd:
            if "--test" in cmd and self.fail_test:
                return Result(1, "", "unknown match policy")
            if "--test" not in cmd and self.fail_restore:
                return Result(1, "", "restore failed")
        return Result(0)


class NoStateRunner(FakeRunner):
    """模拟裁剪内核：xt_conntrack/xt_policy 不存在，--test 直接失败。"""

    def __call__(self, cmd, timeout=30):
        self.calls.append(list(cmd))
        if "iptables-restore" in cmd and "--test" in cmd:
            with open(cmd[-1], "r", encoding="utf-8") as f:
                text = f.read()
            if "conntrack" in text or "-m policy" in text:
                return Result(1, "", "Couldn't load match `conntrack'")
        return Result(0)


def cfg(**over):
    security = {"web": {"allowed_cidrs": "127.0.0.1/32,192.168.10.0/24"},
                "network": {"enabled": True, "management_if": "eth0",
                            "wan_if": "wlx0", "business_if": "eth1",
                            "business_cidrs": "192.168.30.0/24",
                            "allow_ssh": True, "allow_http_8080": True,
                            "forward_default": "drop", "rollback_seconds": 120}}
    for k, v in over.items():
        security["network"][k] = v
    return {"security": security, "mqtt": {}}


def main():
    tmp = tempfile.mkdtemp(prefix="net-")
    try:
        ok = NA.validate({"security": {"network": {"enabled": False}}})
        check("validate.disabled", ok)
        try:
            NA.validate(cfg(management_if=""))
            check("validate.mgmt", False)
        except NA.NetworkError as exc:
            check("validate.mgmt", exc.field == "security.network.management_if")
        try:
            NA.validate(cfg(wan_if=""))
            check("validate.wan", False)
        except NA.NetworkError as exc:
            check("validate.wan", exc.field == "security.network.wan_if")
        try:
            NA.validate(cfg(business_cidrs="192.168.10.0/24"))
            check("validate.overlap", False)
        except NA.NetworkError as exc:
            check("validate.overlap", "重叠" in exc.message)
        try:
            NA.validate(cfg(rollback_seconds=5))
            check("validate.seconds", False)
        except NA.NetworkError as exc:
            check("validate.seconds", "30-600" in exc.message)
        try:
            NA.validate(cfg(forward_default="x"))
            check("validate.fwd", False)
        except NA.NetworkError as exc:
            check("validate.fwd", "drop" in exc.message)

        # 转发白名单校验
        try:
            NA.validate({"security": {"network": {"enabled": False,
                                                   "forward_whitelist_enabled": True,
                                                   "forward_whitelist": "192.168.10.46"}}})
            check("validate.fwdwl_requires_net", False)
        except NA.NetworkError as exc:
            check("validate.fwdwl_requires_net", exc.field == "security.network.forward_whitelist_enabled")
        try:
            NA.validate(cfg(forward_whitelist_enabled=True, forward_whitelist=""))
            check("validate.fwdwl_empty", False)
        except NA.NetworkError as exc:
            check("validate.fwdwl_empty", exc.field == "security.network.forward_whitelist")
        try:
            NA.validate(cfg(forward_whitelist_enabled=True, forward_whitelist="bad-ip"))
            check("validate.fwdwl_bad", False)
        except NA.NetworkError as exc:
            check("validate.fwdwl_bad", exc.field == "security.network.forward_whitelist")
        try:
            NA.validate(cfg(forward_whitelist_enabled=True, forward_whitelist="2001:db8::1"))
            check("validate.fwdwl_v6", False)
        except NA.NetworkError as exc:
            check("validate.fwdwl_v6", "IPv4" in exc.message)
        check("validate.fwdwl_single", bool(NA.validate(cfg(forward_whitelist_enabled=True,
                                                            forward_whitelist="192.168.10.46"))))
        check("validate.fwdwl_cidr", bool(NA.validate(cfg(forward_whitelist_enabled=True,
                                                          forward_whitelist="192.168.10.0/24"))))
        try:
            NA.validate(cfg(business_cidrs="192.168.30.0/24", business_if=""))
            check("validate.business_if_required", False)
        except NA.NetworkError as exc:
            check("validate.business_if_required", exc.field == "security.network.business_if")
        mgmt_single = cfg()
        mgmt_single["security"]["web"]["allowed_cidrs"] = "192.168.10.46"
        check("validate.mgmt_single", bool(NA.validate(mgmt_single)))

        text = NA.render_rules(cfg())
        check("rules.input_drop", ":INPUT DROP" in text)
        check("rules.loopback", "-A INPUT -i lo -j ACCEPT" in text)
        check("rules.ssh", "--dport 22" in text and "192.168.10.0/24" in text)
        check("rules.https", "--dport 8443" in text)
        check("rules.http", "--dport 8080" in text)
        check("rules.mqtt_loopback", "-A INPUT -i lo -p tcp --dport 1883 -j ACCEPT" in text)
        check("rules.mqtts_biz", "-A INPUT -s 192.168.30.0/24 -i eth1 -p tcp --dport 8883 -j ACCEPT" in text)
        check("rules.opcua_biz", "--dport 4840" in text)
        check("rules.masq", "-A POSTROUTING -o wlx0 -j MASQUERADE" in text)
        check("rules.forward_policy", "-m policy --dir in --pol ipsec -j ACCEPT" in text)
        check("rules.final_drop", "-A FORWARD -j DROP" in text)
        check("rules.sha", len(NA.rules_sha(text)) == 64)
        check("rules.deterministic", NA.rules_sha(text) == NA.rules_sha(NA.render_rules(cfg())))

        # 关闭转发白名单：保持原有 mgmt->wan 无条件放行
        check("rules.fwdwl_off_accept",
              "\n-A FORWARD -i eth0 -o wlx0 -j ACCEPT\n" in text)
        check("rules.fwdwl_off_no_drop",
              "\n-A FORWARD -i eth0 -o wlx0 -j DROP\n" not in text)

        fw = NA.render_rules(cfg(forward_whitelist_enabled=True,
                                 forward_whitelist="192.168.10.46,192.168.20.5/24"))
        check("rules.fwdwl_single", "-A FORWARD -s 192.168.10.46/32 -i eth0 -o wlx0 -j ACCEPT" in fw)
        check("rules.fwdwl_canon", "-A FORWARD -s 192.168.20.0/24 -i eth0 -o wlx0 -j ACCEPT" in fw)
        check("rules.fwdwl_default_drop", "\n-A FORWARD -i eth0 -o wlx0 -j DROP\n" in fw)
        check("rules.fwdwl_no_uncond", "\n-A FORWARD -i eth0 -o wlx0 -j ACCEPT\n" not in fw)
        fw_allow = fw.find("-A FORWARD -s 192.168.10.46/32 -i eth0 -o wlx0 -j ACCEPT")
        fw_drop = fw.find("-A FORWARD -i eth0 -o wlx0 -j DROP")
        fw_end = fw.find("-A FORWARD -j DROP")
        ct = fw.find("-A FORWARD -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT")
        check("rules.fwdwl_order",
              ct != -1 and fw_allow != -1 and fw_drop != -1 and fw_end != -1
              and ct < fw_allow < fw_drop < fw_end)
        fw_accept = NA.render_rules(cfg(forward_whitelist_enabled=True,
                                        forward_whitelist="192.168.10.46",
                                        forward_default="accept"))
        check("rules.fwdwl_default_accept",
              ":FORWARD ACCEPT" in fw_accept and "\n-A FORWARD -i eth0 -o wlx0 -j DROP\n" in fw_accept)
        fw_sl = NA.render_rules(cfg(forward_whitelist_enabled=True,
                                    forward_whitelist="192.168.10.46"), stateful=False)
        check("rules.fwdwl_sl_accept",
              "-A FORWARD -s 192.168.10.46/32 -i eth0 -o wlx0 -j ACCEPT" in fw_sl)
        check("rules.fwdwl_sl_drop", "\n-A FORWARD -i eth0 -o wlx0 -j DROP\n" in fw_sl)
        check("rules.fwdwl_sl_no_uncond", "\n-A FORWARD -i eth0 -o wlx0 -j ACCEPT\n" not in fw_sl)
        fw_sl_drop = fw_sl.find("-A FORWARD -i eth0 -o wlx0 -j DROP")
        fw_sl_end = fw_sl.find("-A FORWARD -j DROP")
        check("rules.fwdwl_sl_order", fw_sl_drop != -1 and fw_sl_end != -1 and fw_sl_drop < fw_sl_end)

        plain = NA.render_rules(cfg(allow_ssh=False, allow_http_8080=False, business_if="",
                                    business_cidrs=""))
        check("rules.no_ssh", "--dport 22" not in plain)
        check("rules.no_http", "--dport 8080" not in plain)
        check("rules.no_biz", "eth1" not in plain)

        run = FakeRunner()
        rules_path = os.path.join(tmp, NA.DEFAULT_RULES.lstrip("/"))
        dry = NA.apply(cfg(), dry_run=True, runner=run, base=tmp, schedule=False)
        check("dry.ok", dry.get("ok") and dry.get("dry_run"))
        check("dry.rules", "--dport 8443" in dry.get("rules", ""))
        check("dry.no_file", not os.path.exists(rules_path))
        check("dry.test_called", any("--test" in c for c in run.calls))
        check("dry.stateful", dry.get("stateful") is True)

        stateless = NA.render_rules(cfg(), stateful=False)
        check("rules.stateless_header", "无状态降级" in stateless)
        check("rules.stateless_no_ct", "conntrack" not in stateless and "-m policy" not in stateless)
        check("rules.stateless_reply",
              "-A INPUT -p icmp --icmp-type echo-reply -j ACCEPT" in stateless)
        reply_pos = stateless.find("-A INPUT -p icmp --icmp-type echo-reply -j ACCEPT")
        drop_pos = stateless.find("-A INPUT -j DROP")
        check("rules.stateless_reply_order", reply_pos != -1 and drop_pos != -1 and reply_pos < drop_pos)
        check("rules.stateless_ipsec", "--dport 500" in stateless and "-p esp" in stateless)
        run2 = NoStateRunner()
        dry2 = NA.apply(cfg(), dry_run=True, runner=run2, base=tmp, schedule=False)
        check("dry.fallback", dry2.get("ok") and dry2.get("stateful") is False)
        check("dry.fallback_rules", "无状态降级" in dry2.get("rules", ""))

        run = FakeRunner()
        out = NA.apply(cfg(), runner=run, base=tmp, schedule=False)
        check("apply.ok", out.get("ok") and out.get("commit_token"))
        check("apply.rules_file", os.path.isfile(rules_path))
        check("apply.pending", os.path.isfile(os.path.join(tmp, NA.DEFAULT_PENDING.lstrip("/"))))
        check("apply.restore", any("iptables-restore" in c and "--test" not in c for c in run.calls))
        check("apply.scheduled_false", out.get("scheduled") is False)
        st = NA.status(cfg(), tmp)
        check("status.enabled", st.get("enabled") is True)
        check("status.pending", bool(st.get("pending")))
        check("status.rules", st.get("rules_present") is True)
        fw_cfg = cfg(forward_whitelist_enabled=True, forward_whitelist="192.168.10.46")
        st_fw = NA.status(fw_cfg, tmp)
        check("status.fwdwl_enabled", st_fw.get("forward_whitelist_enabled") is True)
        check("status.fwdwl_list", st_fw.get("forward_whitelist") == ["192.168.10.46"])
        dry_fw = NA.apply(fw_cfg, dry_run=True, runner=FakeRunner(), base=tmp, schedule=False)
        check("dry.fwdwl_rules",
              "-A FORWARD -s 192.168.10.46/32 -i eth0 -o wlx0 -j ACCEPT" in dry_fw.get("rules", ""))

        try:
            NA.confirm("bad", base=tmp, runner=run)
            check("confirm.bad", False)
        except NA.NetworkError as exc:
            check("confirm.bad", "不匹配" in exc.message)
        token = out["commit_token"]
        conf = NA.confirm(token, base=tmp, runner=run)
        check("confirm.ok", conf.get("ok"))
        check("confirm.applied", os.path.isfile(os.path.join(tmp, NA.DEFAULT_APPLIED.lstrip("/"))))
        check("confirm.pending_cleared", not NA._read_json(os.path.join(tmp, NA.DEFAULT_PENDING.lstrip("/")), {}).get("token"))
        check("confirm.timer_stopped", any(c and c[-1].endswith(".timer") for c in run.calls))
        st = NA.status(cfg(), tmp)
        check("status.applied", st.get("rules_sha256") == out.get("sha256"))
        check("status.no_pending", st.get("pending") is None)

        rb = NA.rollback(token, base=tmp, runner=run)
        check("rollback.ok", rb.get("rolled_back"))
        check("rollback.applied_cleared", not NA._read_json(os.path.join(tmp, NA.DEFAULT_APPLIED.lstrip("/")), {}).get("token"))
        check("rollback.no_old_file", not os.path.exists(rules_path))

        run = FakeRunner()
        run.fail_test = True
        try:
            NA.apply(cfg(), runner=run, base=tmp, schedule=False)
            check("test.fail", False)
        except NA.NetworkError as exc:
            check("test.fail", "检查失败" in exc.message)
        try:
            NA.apply(cfg(enabled=False), runner=run, base=tmp, schedule=False)
            check("apply.disabled", False)
        except NA.NetworkError as exc:
            check("apply.disabled", "启用" in exc.message)
        try:
            NA.rollback(base=tmp, runner=run)
            check("rollback.empty", False)
        except NA.NetworkError as exc:
            check("rollback.empty", "没有可回滚" in exc.message)

        # 旧文件备份与恢复
        run = FakeRunner()
        os.makedirs(os.path.dirname(rules_path), exist_ok=True)
        with open(rules_path, "w", encoding="utf-8") as f:
            f.write("# old rules\n")
        out2 = NA.apply(cfg(), runner=run, base=tmp, schedule=False)
        check("apply.backup", bool(out2.get("backup")) and os.path.isfile(out2["backup"]))
        NA.rollback(out2["commit_token"], base=tmp, runner=run)
        check("rollback.old_text", open(rules_path, encoding="utf-8").read() == "# old rules\n")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [c for c in checks if not c[1]]
    for name, ok, detail in checks:
        print("%s %s%s" % ("PASS" if ok else "FAIL", name, (" :: " + detail) if detail and not ok else ""))
    print("total=%d passed=%d failed=%d" % (len(checks), len(checks) - len(failed), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
