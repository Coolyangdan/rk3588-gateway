#!/bin/sh
# ============================================================
# gateway-netcfg.sh -- 开机网络/防火墙收尾(幂等)
# 由 gateway-netcfg.service 调用: After=network-online.target systemd-networkd.service
# 只做 networkd/wpa_supplicant 管不到的那部分: WAN 网卡确认 + nat MASQUERADE 兜底
# ============================================================
set -e

CONF=/etc/gateway/netcfg.conf
LOG=/var/log/gateway/netcfg.log

log() { printf '%s %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG" >/dev/null 2>&1 || true; }
warn() { log "WARN $*"; }

# 取配置(缺文件就用内置默认, 不让开机脚本挂掉)
WIFI_IF=wlan0
LAN_IF=eth0
# 与 bake-rootfs.sh 的 LAN_ADDR 默认值保持一致; 不要用 .1(与现场锐捷网关撞车)
LAN_CIDR=192.168.10.48/24
if [ -r "$CONF" ]; then
  # shellcheck disable=SC1090
  . "$CONF"
fi

log "start wifi_if=$WIFI_IF lan_if=$LAN_IF"

# --- 1. 网卡必须 UP(否则 wpa_supplicant 拿不到事件) ---
if ip link show "$WIFI_IF" >/dev/null 2>&1; then
  ip link set "$WIFI_IF" up || warn "拉不起 $WIFI_IF"
else
  warn "网卡 $WIFI_IF 不存在(USB WiFi 没插? 名字变了?)"
fi

# --- 2. LAN 静态地址兜底(networkd 正常时已配好, 这里只补漏) ---
if ip link show "$LAN_IF" >/dev/null 2>&1; then
  ip link set "$LAN_IF" up || warn "拉不起 $LAN_IF"
  if ! ip -4 addr show "$LAN_IF" | grep -q 'inet '; then
    ip addr add "$LAN_CIDR" dev "$LAN_IF" || warn "配 LAN 地址失败"
    log "补配 LAN 地址 $LAN_CIDR"
  fi
fi

# --- 3. 转发 ---
sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || warn "ip_forward 设置失败"

# --- 4. nat MASQUERADE 兜底(rules.v4 若已装好会命中 -C) ---
WAN="$WIFI_IF"
if [ -n "$WAN_IF" ]; then WAN="$WAN_IF"; fi
if iptables-legacy -t nat -C POSTROUTING -o "$WAN" -j MASQUERADE 2>/dev/null; then
  log "nat MASQUERADE 已在($WAN)"
else
  if iptables-legacy -t nat -A POSTROUTING -o "$WAN" -j MASQUERADE 2>/dev/null; then
    log "补加 nat MASQUERADE($WAN)"
  else
    warn "nat 表不可用, 跳过 MASQUERADE"
  fi
fi

# --- 5. IPsec 流豁免(nat 表)兜底: --image 装过就命中, 没装也无害 ---
if [ -r /etc/gateway/ipsec.env ]; then
  # shellcheck disable=SC1091
  . /etc/gateway/ipsec.env
  if [ -n "$IPSEC_LOCAL_NET" ] && [ -n "$IPSEC_REMOTE_NET" ]; then
    iptables-legacy -t nat -C POSTROUTING -s "$IPSEC_LOCAL_NET" -d "$IPSEC_REMOTE_NET" -j RETURN 2>/dev/null || \
      iptables-legacy -t nat -I POSTROUTING 1 -s "$IPSEC_LOCAL_NET" -d "$IPSEC_REMOTE_NET" -j RETURN 2>/dev/null || warn "IPsec nat 豁免失败"
  fi
fi

# --- 6. MQTT broker 必须在听(uplink 依赖本机 broker) ---
if command -v mosquitto >/dev/null 2>&1; then
  if ! systemctl is-active --quiet mosquitto; then
    warn "mosquitto 未运行, 尝试拉起"
    systemctl start mosquitto || warn "mosquitto 起不来"
  fi
fi

log "done"
