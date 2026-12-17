#!/usr/bin/env bash
# ============================================================
# ipsec_status.sh —— IPsec 隧道体检
# 用法: sudo TEST_IP=192.168.20.10 bash ipsec_status.sh
# 退出码: 0 = 有已建立的隧道; 1 = 没有
# ============================================================
set -o pipefail
if [ -z "$LOCAL_NET" ];  then LOCAL_NET="192.168.10.0/24"; fi
if [ -z "$REMOTE_NET" ]; then REMOTE_NET="192.168.20.0/24"; fi
if [ -z "$TEST_IP" ];    then TEST_IP=""; fi

echo "== 内核 =="
echo "  uname -r : $(uname -r)"
for m in xfrm esp4 ah4 authenc seqiv iptable_filter; do
  if lsmod | grep -q "^$m"; then echo "  mod $m: 已加载"; else echo "  mod $m: 未加载"; fi
done

echo
echo "== 配置与角色 =="
HAS_I=0; HAS_R=0
[ -f /etc/swanctl/conf.d/gateway.conf ] && HAS_I=1
[ -f /etc/swanctl/conf.d/gateway-responder.conf ] && HAS_R=1
if [ "$HAS_I" = "1" ] && [ "$HAS_R" = "1" ]; then
  ROLE=both
elif [ "$HAS_I" = "1" ]; then
  ROLE=initiator
elif [ "$HAS_R" = "1" ]; then
  ROLE=responder
else
  ROLE=none
fi
echo "  角色(MODE): $ROLE"
echo "  gateway.conf:           $([ -f /etc/swanctl/conf.d/gateway.conf ] && echo 存在 || echo 无)"
echo "  gateway-responder.conf: $([ -f /etc/swanctl/conf.d/gateway-responder.conf ] && echo 存在 || echo 无)"
if [ "$ROLE" = "responder" ] || [ "$ROLE" = "both" ]; then
  echo "  UDP 500/4500: $(ss -lun 2>/dev/null | awk 'NR>1 {print $5}' | grep -oE ':(500|4500)$' | sort -u | tr '\n' ' ')"
fi
if [ -f /etc/swanctl/psk.txt ]; then
  echo "  psk.txt 权限: $(stat -c '%a %U:%G' /etc/swanctl/psk.txt)"
else
  echo "  psk.txt: 不存在(隧道起不来)"
fi

echo
echo "== 服务 =="
echo "  strongswan: $(systemctl is-active strongswan 2>/dev/null)"
echo "  strongswan-starter(应 inactive): $(systemctl is-active strongswan-starter 2>/dev/null)"

echo
echo "== IKE SA / CHILD SA =="
swanctl --list-sas 2>/dev/null || echo "  (swanctl 无输出)"
echo
echo "  xfrm state  条数: $(ip xfrm state 2>/dev/null | grep -c '^src')"
echo "  xfrm policy 条数: $(ip xfrm policy 2>/dev/null | grep -c '^src')"

echo
echo "== 防火墙 =="
IPT=iptables-legacy
command -v "$IPT" >/dev/null 2>&1 || IPT=iptables
if $IPT -t nat -C POSTROUTING -s "$LOCAL_NET" -d "$REMOTE_NET" -j RETURN 2>/dev/null; then
  echo "  nat 豁免规则: 在"
else
  echo "  nat 豁免规则: 不在(内网互访会被伪装, 大概率不通)"
fi
echo "  ip_forward: $(cat /proc/sys/net/ipv4/ip_forward)"
echo "  rp_filter(all): $(cat /proc/sys/net/ipv4/conf/all/rp_filter)   (2=宽松, IPsec 必需)"

if [ -n "$TEST_IP" ]; then
  echo
  echo "== 连通性 =="
  if ping -c 2 -W 2 "$TEST_IP" >/dev/null 2>&1; then
    echo "  ping $TEST_IP: 通"
  else
    echo "  ping $TEST_IP: 不通"
  fi
fi

echo
if swanctl --list-sas 2>/dev/null | grep -q INSTALLED; then
  echo "结论: 隧道已建立 OK"
  exit 0
else
  echo "结论: 没有已建立的隧道 (先看上面哪一项不对)"
  exit 1
fi
