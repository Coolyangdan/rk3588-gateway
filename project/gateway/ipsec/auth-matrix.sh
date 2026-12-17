#!/usr/bin/env bash
# ============================================================
# auth-matrix.sh —— 认证能力矩阵体检（只读，不改任何文件）
#
# 回答一个问题: 这台板子现在到底能用哪几种认证?
# 每种认证看三件事:
#   1) 协议插件在不在        libstrongswan-<eap-xxx>.so
#   2) 承载/提供者插件在不在  eap-aka 还要 provider(软SIM 3gpp 或 读卡器 pcsc)
#   3) 凭据在不在            psk.txt / 证书 / secrets 里的 EAP 密钥
# 三者齐 = READY, 缺插件 = MISSING, 只有插件没凭据 = NEED-CRED
#
# 用法:
#   sudo bash auth-matrix.sh
#   sudo bash auth-matrix.sh --json     # 机器可读(每行一个 auth, 便于脚本比对)
#
# 退出码: 0 表示检查跑完了(不代表全部 READY); 2 表示参数错误
# ============================================================
set -o pipefail

PLUG=$SWAN_PLUGINS
[ -n "$PLUG" ] || PLUG=/usr/lib/ipsec/plugins
SWAN=$SWAN_DIR
[ -n "$SWAN" ] || SWAN=/etc/swanctl
CFD=$SWAN/conf.d
# 缺陷#14: charon 实际只读 /etc/strongswan.d/charon; 老版本写在 $SWAN_DIR 下, 兼容探测
CHARON=${CHARON_D_DIR:-/etc/strongswan.d/charon}
[ -d "$CHARON" ] || CHARON=$SWAN/strongswan.d/charon

ok()      { echo "  [OK]     $*"; }
missing() { echo "  [MISS]   $*"; }
warn()    { echo "  [WARN]   $*"; }
info()    { echo "  [--]     $*"; }
step()    { echo; echo "== $* =="; }

JSON=0
case "$1" in
  "") ;;
  --json) JSON=1 ;;
  *) echo "用法: bash auth-matrix.sh [--json]" >&2; exit 2 ;;
esac

have() { [ -f "$PLUG/$1" ]; }

# ---------- 0) 环境 ----------
if [ "$JSON" = "0" ]; then
  step "0) 环境"
  echo "  内核: $(uname -r)   架构: $(uname -m)"
  if command -v swanctl >/dev/null 2>&1; then
    ok "swanctl: $(command -v swanctl)"
  else
    missing "没有 swanctl（apt-get install -y strongswan-swanctl）"
  fi
  if command -v ipsec >/dev/null 2>&1; then
    V=$(ipsec version 2>/dev/null | head -1)
    info "版本: $V"
  fi
  if [ -d "$PLUG" ]; then
    N=$(ls -1 "$PLUG"/libstrongswan-*.so 2>/dev/null | wc -l)
    info "插件目录 $PLUG 里有 $N 个 .so"
  else
    missing "插件目录不存在: $PLUG"
  fi
  SVC=$(systemctl is-active strongswan 2>/dev/null)
  info "strongswan 服务: $SVC"
fi

# ---------- 1) 插件清单 ----------
AKA=0
have libstrongswan-eap-aka.so && AKA=1
PROV=0
PROVN=""
if have libstrongswan-eap-sim-pcsc.so; then PROV=1; PROVN="eap-sim-pcsc(读卡器)"; fi
if ls "$PLUG"/libstrongswan-*3gpp*.so >/dev/null 2>&1; then PROV=1; PROVN="$PROVN eap-aka-3gpp(软SIM)"; fi
AKA_ALL=0
[ "$AKA" = "1" ] && [ "$PROV" = "1" ] && AKA_ALL=1

TLSP=0
have libstrongswan-eap-tls.so && TLSP=1
MSCH=0
have libstrongswan-eap-mschapv2.so && MSCH=1
RADP=0
have libstrongswan-eap-radius.so && RADP=1
PEMP=0
have libstrongswan-pem.so && PEMP=1

if [ "$JSON" = "0" ]; then
  step "1) 认证相关插件"
  if [ "$AKA" = "1" ]; then ok "eap-aka 协议插件: libstrongswan-eap-aka.so"
  else missing "eap-aka 协议插件缺失（apt-get install -y libcharon-extra-plugins）"; fi
  if [ "$PROV" = "1" ]; then ok "SIM 提供者: $PROVN"
  elif [ "$AKA" = "1" ]; then
    missing "SIM 提供者缺失 —— 只有协议骨架，AKA 一定认证失败"
    info "   修: sudo bash build-aka-provider.sh（源码编 eap-aka-3gpp）"
  fi
  if [ "$TLSP" = "1" ]; then ok "eap-tls 插件: libstrongswan-eap-tls.so"
  else missing "eap-tls 插件缺失（apt-get install -y libcharon-extra-plugins）"; fi
  if [ "$MSCH" = "1" ]; then ok "eap-mschapv2 插件: libstrongswan-eap-mschapv2.so"
  else
    missing "eap-mschapv2 插件缺失（发行版不打包）"
    info "   修: sudo bash build-aka-provider.sh（同源一起编）"
  fi
  if [ "$RADP" = "1" ]; then ok "eap-radius 插件: libstrongswan-eap-radius.so"
  else missing "eap-radius 插件缺失（apt-get install -y libcharon-extra-plugins）"; fi
  if [ "$PEMP" = "1" ]; then ok "pem 插件（证书加载）: libstrongswan-pem.so"
  else warn "pem 插件缺失：证书认证会加载失败"; fi
fi

# ---------- 2) charon 里的插件开关 ----------
if [ "$JSON" = "0" ]; then
  step "2) charon 插件开关（/etc/strongswan.d 与 /etc/swanctl/strongswan.d）"
  FOUND=0
  for d in /etc/strongswan.d/charon "$CHARON"; do
    [ -d "$d" ] || continue
    HIT=$(grep -rhE '^[[:space:]]*(eap-aka|eap-aka-3gpp|eap-tls|eap-mschapv2|eap-radius)[[:space:]]*\{' "$d" 2>/dev/null | head -5)
    [ -n "$HIT" ] && { FOUND=1; info "$d 里有显式开关"; }
  done
  [ "$FOUND" = "0" ] && info "没有显式插件开关文件（用发行版默认，插件按编译时的 load 值加载）"
  if command -v swanctl >/dev/null 2>&1; then
    LOADED=$(swanctl --list-plugins 2>/dev/null | grep -Ec 'eap-aka|eap-tls|eap-mschapv2|eap-radius')
    if [ -n "$LOADED" ]; then
      info "swanctl --list-plugins 命中的 EAP 相关行数: $LOADED"
    else
      info "swanctl --list-plugins 不可用或无输出（老版本），跳过"
    fi
  fi
fi

# ---------- 3) 凭据 ----------
PSKOK=0; [ -s "$SWAN/psk.txt" ] && PSKOK=1
CERTDIR=$CERT_DIR
[ -n "$CERTDIR" ] || CERTDIR=$SWAN
CERT=$CERTDIR/x509/gateway.pem
KEY=$CERTDIR/private/gateway.key
CA=$CERTDIR/x509ca/ca.pem
CERTOK=0
[ -s "$CERT" ] && [ -s "$KEY" ] && [ -s "$CA" ] && CERTOK=1

SECRETS=""
for f in "$SWAN"/*.secrets "$SWAN"/secrets.conf "$CFD"/*secrets*.conf; do
  [ -s "$f" ] && SECRETS="$SECRETS $f"
done
# 也可能写在与连接同一个 .conf 里(secrets { ... } 块)
for f in "$CFD"/*.conf; do
  [ -s "$f" ] || continue
  grep -q '^[[:space:]]*secrets[[:space:]]*{' "$f" 2>/dev/null && SECRETS="$SECRETS $f"
done
SEED_OK=0
for f in $SECRETS; do
  if grep -q 'secret = 0x' "$f" 2>/dev/null; then SEED_OK=1; fi
done
MSCHOK=0
for f in $SECRETS; do
  if grep -q 'eap-' "$f" 2>/dev/null && grep -q 'secret = "' "$f" 2>/dev/null; then MSCHOK=1; fi
done
RADOK=0
if [ -f "$CHARON/99-gateway-auth.conf" ] && grep -q 'eap-radius' "$CHARON/99-gateway-auth.conf" 2>/dev/null; then RADOK=1; fi

if [ "$JSON" = "0" ]; then
  step "3) 凭据"
  if [ "$PSKOK" = "1" ]; then ok "PSK: $SWAN/psk.txt ($(stat -c '%a %U:%G' "$SWAN/psk.txt" 2>/dev/null))"
  else info "PSK: 无 $SWAN/psk.txt"; fi
  if [ "$CERTOK" = "1" ]; then ok "证书三元组齐: $CERT + $KEY + $CA"
  else info "证书: 缺 $CERT / $KEY / $CA 之一（sudo bash gen-certs.sh）"; fi
  if [ -n "$SECRETS" ]; then
    for f in $SECRETS; do
      info "secrets: $f ($(stat -c '%a %U:%G' "$f" 2>/dev/null))"
    done
  else
    info "secrets: 无"
  fi
  if [ "$SEED_OK" = "1" ]; then ok "EAP-AKA 的 K/OPc 二进制密钥在 secrets 里（0x 前缀）"
  else info "EAP-AKA: secrets 里没有 0x 开头的 K+OPc"; fi
  if [ "$MSCHOK" = "1" ]; then ok "EAP-MSCHAPv2 的用户名/密码在 secrets 里"
  else info "EAP-MSCHAPv2: secrets 里没有用户密码条目"; fi
  if [ "$RADOK" = "1" ]; then ok "RADIUS 后端配置在 $CHARON/99-gateway-auth.conf"
  else info "RADIUS: 无 99-gateway-auth.conf"; fi
fi

# ---------- 4) 现有 conf.d ----------
if [ "$JSON" = "0" ]; then
  step "4) 已加载的连接文件"
  if [ -d "$CFD" ]; then
    N=0
    for f in "$CFD"/*.conf; do
      [ -f "$f" ] || continue
      N=$((N+1))
      CN=$(grep -m1 -E '^[[:space:]]+[A-Za-z0-9_-]+[[:space:]]*\{' "$f" 2>/dev/null | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*{.*//')
      [ -n "$CN" ] || CN=$(grep -m1 -E '^[A-Za-z0-9_-]+[[:space:]]*\{' "$f" 2>/dev/null | sed -e 's/[[:space:]]*{.*//')
      A=$(grep -m1 -E 'auth[[:space:]]*=' "$f" 2>/dev/null | sed -e 's/^[[:space:]]*//')
      info "$(basename "$f")  connection=$CN  $A"
    done
    [ "$N" = "0" ] && info "$CFD 里没有 .conf"
  else
    info "没有目录 $CFD"
  fi
fi

# ---------- 5) 矩阵 ----------
row() {
  RA=$1
  RR=$2
  RS=$3
  if [ "$JSON" = "1" ]; then
    echo "{\"auth\":\"$RA\",\"role\":\"$RR\",\"state\":\"$RS\"}"
  else
    printf '  %-14s %-26s %s\n' "$RA" "$RR" "$RS"
  fi
}

ST_PSK=NEED-CRED; [ "$PSKOK" = "1" ] && ST_PSK=READY
ST_CERT=NEED-CRED; if [ "$CERTOK" = "1" ] && [ "$PEMP" = "1" ]; then ST_CERT=READY; fi
ST_AKA=MISSING
if [ "$AKA_ALL" = "1" ]; then
  ST_AKA=NEED-CRED
  [ "$SEED_OK" = "1" ] && ST_AKA=READY
fi
ST_TLS=MISSING
if [ "$TLSP" = "1" ]; then
  ST_TLS=NEED-CRED
  [ "$CERTOK" = "1" ] && ST_TLS=READY
fi
ST_MSCH=MISSING
if [ "$MSCH" = "1" ]; then
  ST_MSCH=NEED-CRED
  [ "$MSCHOK" = "1" ] && ST_MSCH=READY
fi
ST_RAD=MISSING
if [ "$RADP" = "1" ]; then
  ST_RAD=NEED-CRED
  [ "$RADOK" = "1" ] && ST_RAD=READY
fi

if [ "$JSON" = "0" ]; then
  step "5) 认证矩阵"
  echo "  AUTH           角色                        状态"
  echo "  ------------------------------------------------------------------"
fi
row psk          "initiator / both"             "$ST_PSK"
row cert         "initiator / responder / both" "$ST_CERT"
row eap-aka      "initiator"                    "$ST_AKA"
row eap-tls      "initiator"                    "$ST_TLS"
row eap-mschapv2 "initiator"                    "$ST_MSCH"
row eap-radius   "responder / both"             "$ST_RAD"

if [ "$JSON" = "0" ]; then
  READY=0
  for s in "$ST_PSK" "$ST_CERT" "$ST_AKA" "$ST_TLS" "$ST_MSCH" "$ST_RAD"; do
    if [ "$s" = "READY" ]; then READY=$((READY+1)); fi
  done
  echo
  echo "  READY $READY / 6"
  step "6) 下一步"
  if [ "$ST_AKA" != "READY" ] || [ "$ST_MSCH" != "READY" ]; then
    info "缺软 SIM / mschapv2 插件时:"
    info "  sudo SRC_TARBALL=/root/strongswan-5.9.5.tar.gz bash build-aka-provider.sh"
  fi
  if [ "$ST_AKA" != "READY" ]; then
    info "EAP-AKA 装好插件后这样配:"
    info "  sudo AUTH=eap-aka MODE=initiator EAP_ID=<IMSI> REMOTE_GW=<对端IP> AKA_IMSI=<IMSI> AKA_K=<32hex> AKA_OPC=<32hex> bash install-ipsec.sh"
  fi
  info "改完配置统一生效: sudo swanctl --load-all"
  info "板上全量体检:   sudo bash board_p0.sh"
fi
exit 0
