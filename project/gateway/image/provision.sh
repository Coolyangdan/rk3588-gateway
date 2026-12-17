#!/bin/sh
# ============================================================
# gateway-provision.sh -- 首次启动配给(镜像里不含任何密钥)
# 由 gateway-provision.service 调用: ConditionPathExists=!/var/lib/gateway/device.json
# 幂等: 已存在 device.json 就直接退出, 不覆盖现场身份
# ============================================================
set -e

STATE_DIR=/var/lib/gateway
ETC_DIR=/etc/gateway
DEVICE_JSON=$STATE_DIR/device.json
RELEASE_FILE=$ETC_DIR/image-release

log() { printf '[provision] %s\n' "$*"; }
warn() { printf '[provision][warn] %s\n' "$*" >&2; }

log "start"

# --- 1. 目录骨架 ---
mkdir -p $STATE_DIR/inbox $STATE_DIR/processed $STATE_DIR/out
mkdir -p $ETC_DIR
mkdir -p /var/log/gateway
chmod 755 $STATE_DIR
chmod 700 $STATE_DIR/inbox
chmod 755 $STATE_DIR/processed $STATE_DIR/out

# --- 2. 内核模块索引自愈(缺 .bin 或 bake 留了 need-depmod 时重建) ---
KREL=$(uname -r)
MD=/lib/modules/$KREL
MARKER=$ETC_DIR/need-depmod
NEED_DEPMOD=0
[ -f "$MARKER" ] && NEED_DEPMOD=1
[ -s "$MD/modules.dep.bin" ] || NEED_DEPMOD=1
[ -s "$MD/modules.dep.bin" ] && [ "$MD/modules.dep.bin" -ot "$MD/modules.dep" ] && NEED_DEPMOD=1
if [ "$NEED_DEPMOD" = "1" ]; then
  log "重建 modules.dep.bin (KREL=$KREL)"
  depmod -a "$KREL" 2>/dev/null || warn "depmod -a 失败"
  rm -f "$MARKER" 2>/dev/null || true
  if [ -s "$MD/modules.dep.bin" ]; then
    log "modules.dep.bin 已生成"
  else
    warn "modules.dep.bin 仍缺失, 开机模块可能未加载"
  fi
  for m in esp4 ah4 esp6 ah6 authenc seqiv xcbc xt_esp iptable_filter; do
    modprobe "$m" 2>/dev/null || warn "modprobe $m 失败"
  done
fi

# --- 3. device.json 只生成一次 ---
if [ -f "$DEVICE_JSON" ]; then
  log "device.json 已存在, 跳过配给"
  exit 0
fi

SERIAL=""
if [ -r /proc/device-tree/serial-number ]; then
  SERIAL=$(tr -d '\000' < /proc/device-tree/serial-number 2>/dev/null || true)
fi
if [ -z "$SERIAL" ] && [ -r /sys/class/net/eth0/address ]; then
  SERIAL=$(cat /sys/class/net/eth0/address)
fi

IMAGE_VERSION=unknown
if [ -r "$RELEASE_FILE" ]; then
  IMAGE_VERSION=$(sed -n 's/^image_version=//p' "$RELEASE_FILE" | head -n 1)
  [ -n "$IMAGE_VERSION" ] || IMAGE_VERSION=unknown
fi

# 随机身份用 python3(镜像自带), 不用 uuidgen(未必有)
python3 - "$DEVICE_JSON" "$SERIAL" "$IMAGE_VERSION" <<'PYEOF'
import json, os, secrets, sys, time

path, serial, image_version = sys.argv[1], sys.argv[2], sys.argv[3]
dev = {
    'schema': 1,
    'device_id': 'gw-' + secrets.token_hex(8),
    'serial': serial or 'unknown',
    'image_version': image_version,
    'provisioned_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
    'api_token': secrets.token_urlsafe(32),
    'note': '本文件由 gateway-provision.service 首次启动生成; 含 api_token, 请勿外发',
}
tmp = path + '.tmp'
with open(tmp, 'w', encoding='utf-8') as f:
    json.dump(dev, f, ensure_ascii=False, indent=2)
    f.write('\n')
os.chmod(tmp, 0o600)
os.replace(tmp, path)
print('[provision] device_id=%s' % dev['device_id'])
PYEOF

chown root:root "$DEVICE_JSON" 2>/dev/null || true
chmod 600 "$DEVICE_JSON"

# --- 4. IPsec 目录权限(密钥目录 700, 有文件就 600) ---
if [ -d /etc/swanctl ]; then
  mkdir -p /etc/swanctl/conf.d /etc/swanctl/private /etc/swanctl/x509 /etc/swanctl/x509ca /etc/swanctl/psk
  chmod 700 /etc/swanctl/private /etc/swanctl/psk
  chmod 600 /etc/swanctl/private/* /etc/swanctl/psk/* 2>/dev/null || true
fi

# --- 5. 队列库目录(真正的 db 由服务创建) ---
if [ ! -f $STATE_DIR/queue.db ]; then
  log "queue.db 未建, 由 gateway-control 首次启动创建"
fi

log "done: $DEVICE_JSON"
