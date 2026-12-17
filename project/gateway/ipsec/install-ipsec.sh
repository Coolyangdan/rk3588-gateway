#!/usr/bin/env bash
# ============================================================
# install-ipsec.sh —— 在 RK3588 板上把「站点到站点」IPsec 隧道装起来
#
# 设计原则(重要): 这个脚本【不碰镜像、不重烧】。
#   只做三件事: 加载 .ko 模块 / 落配置 / 起服务。
#   所以你之前手工配的 amixer、iptables 之类全都保留。
#
# 两个正交的选择: 角色 MODE x 认证 AUTH
#
# 角色 MODE(默认 initiator):
#   MODE=initiator  板子主动连对端 —— 工厂侧没有公网 IP 时的常规形态
#   MODE=responder  板子当服务端, 等对端连进来 —— 要求 UDP 500/4500 能到达板子
#                   (公网 IP 或路由器端口映射; 运营商 CGNAT 下不可用)
#   MODE=both       两个方向都试: 两条 connection 同时加载, 谁先发起都能通
#
# 认证 AUTH(默认 psk):
#   AUTH=psk       两端共用一串密钥, 最简单, 适合第一次打通
#   AUTH=cert      X.509 双向证书, 生产首选; 用 gen-certs.sh 生成
#   AUTH=eap-aka   网关当 EAP-AKA 客户端(连运营商/对端), 用 K/OPc 软 SIM
#                  发行版没打包 SIM provider, 先跑 sudo bash build-aka-provider.sh
#   AUTH=eap-tls    网关用客户端证书做 EAP-TLS 客户端(证书由 gen-certs.sh 生成)
#   AUTH=eap-mschapv2 用户名+密码的 EAP 客户端(部署最轻, 但密码强度就是全部安全性)
#   AUTH=eap-radius 网关当 EAP 服务端, EAP 报文转给 RADIUS(适合运维远程接入)
#   注意: 角色与认证的搭配有限制, 脚本会直接拒绝非法组合, 见下面校验
#
# 用法(在板子上, 和本脚本同目录):
#   sudo REMOTE_GW=203.0.113.9 VPN_PSK='你的长随机串' bash install-ipsec.sh
#   sudo MODE=responder VPN_PSK='你的长随机串' bash install-ipsec.sh
#   sudo AUTH=cert MODE=both bash install-ipsec.sh
#   sudo AUTH=eap-radius MODE=responder RADIUS_SERVER=192.168.30.10 \
#        RADIUS_SECRET='radius共享密钥' bash install-ipsec.sh
#   sudo AUTH=eap-aka EAP_ID=460001234567890 REMOTE_GW=203.0.113.9 \
#        AKA_K=<32hex> AKA_OPC=<32hex> bash install-ipsec.sh
#   sudo AUTH=eap-tls REMOTE_GW=203.0.113.9 bash install-ipsec.sh
#   sudo AUTH=eap-mschapv2 EAP_ID=ops1 EAP_PASSWORD='账号密码' REMOTE_GW=203.0.113.9 bash install-ipsec.sh
#
# 常用可覆盖变量:
#   MODE       =initiator         initiator|responder|both
#   AUTH       =psk               psk|cert|eap-aka|eap-radius
#   LOCAL_NET  =192.168.10.0/24   本机 LAN 侧网段(要暴露给对端的)
#   REMOTE_NET =192.168.20.0/24   对端内网段
#   REMOTE_GW  =<对端公网IP>      MODE=initiator|both 或 AUTH=eap-aka 时必填
#   LOCAL_ID   =gateway@atk       本端身份
#   REMOTE_ID  =peer@plant        对端身份(响应方靠它做白名单; 写 %any 即不校验)
#                                证书模式 + Windows 原生客户端: 必须写 CN=peer@plant
#                                (Windows 发证书 Subject DN; 裸 CN 会被判 no matching peer config)
#   MOD_SRC    =<.ko 目录>        新编出来的 esp4.ko 等放哪, 给了就自动拷+depmod
#   APPLY_MTU  =0                 置 1 才把 WAN 口 MTU 降到 1400
#   DRY_RUN    =0                 置 1 只打印要做什么, 不真改
#   CERT_DIR   =/etc/swanctl      证书/软 SIM 的根目录
#   LOCAL_CERT / LOCAL_KEY / CA_CERT   默认 $CERT_DIR/x509/gateway.pem 等
#   RADIUS_SERVER / RADIUS_SECRET / RADIUS_AUTH_PORT / RADIUS_ACCT_PORT
#   EAP_ID                          EAP-AKA 的 EAP 身份(通常 IMSI)
#   AKA_IMSI        EAP_ID          软 SIM 的 IMSI, 不填就用 EAP_ID
#   EAP_PASSWORD                    EAP-MSCHAPv2 的账号密码(写进 secrets, 600)
#   AKA_K / AKA_OPC                 软 SIM 的 K 与 OPc, 各 32 位 hex(=16 字节)
#                                   不给则复用已存在的 secrets 文件
#   POOL_CIDR  =10.98.0.0/24      远程接入(EAP/证书客户端)分到的虚拟 IP 段
#   POOL_ADDRS =10.98.0.2-10.98.0.254  实际可分配区间(默认由 POOL_CIDR 推出)
#   IMAGE_ROOT =<rootfs 树>       置了就是镜像模式: 只往树里落文件, 不加载模块、
#                                不装包、不起服务(云端/构建机改镜像参数用)
#                                例: sudo IMAGE_ROOT=/root/.../ubuntu/binary \
#                                        MODE=initiator REMOTE_GW=203.0.113.9 \
#                                        bash install-ipsec.sh
# ============================================================
# 参数只认环境变量: 旧写法 "bash install-ipsec.sh MODE=... AUTH=..." 会被当成位置参数,
# MODE/AUTH 静默回落到 initiator/psk, 隧道参数与预期不符(缺陷28)
if [ $# -gt 0 ]; then
  echo "参数必须用环境变量形式, 例如: sudo AUTH=cert MODE=responder bash install-ipsec.sh" >&2
  exit 2
fi
set -o pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"

if [ -z "$LOCAL_NET" ];  then LOCAL_NET="192.168.10.0/24"; fi
if [ -z "$REMOTE_NET" ]; then REMOTE_NET="192.168.20.0/24"; fi
if [ -z "$REMOTE_GW" ];  then REMOTE_GW=""; fi
if [ -z "$WAN_IF" ];     then WAN_IF=""; fi
if [ -z "$LOCAL_ID" ];   then LOCAL_ID="gateway@atk"; fi
if [ -z "$REMOTE_ID" ];  then REMOTE_ID="peer@plant"; fi
if [ -z "$MOD_SRC" ];    then MOD_SRC=""; fi
if [ -z "$VPN_PSK" ];    then VPN_PSK=""; fi
if [ -z "$VPN_PSK_FORCE" ]; then VPN_PSK_FORCE="0"; fi
if [ -z "$APPLY_MTU" ];  then APPLY_MTU="0"; fi
if [ -z "$DRY_RUN" ];    then DRY_RUN="0"; fi
if [ -z "$MODE" ];       then MODE="initiator"; fi
if [ -z "$AUTH" ];       then AUTH="psk"; fi
if [ -z "$CERT_DIR" ];   then CERT_DIR="/etc/swanctl"; fi
if [ -z "$LOCAL_CERT" ]; then LOCAL_CERT="$CERT_DIR/x509/gateway.pem"; fi
if [ -z "$LOCAL_KEY" ];  then LOCAL_KEY="$CERT_DIR/private/gateway.key"; fi
if [ -z "$CA_CERT" ];    then CA_CERT="$CERT_DIR/x509ca/ca.pem"; fi
if [ -z "$EAP_ID" ];     then EAP_ID=""; fi
if [ -z "$AKA_IMSI" ];  then AKA_IMSI=""; fi
if [ -z "$AKA_K" ];     then AKA_K=""; fi
if [ -z "$AKA_OPC" ];   then AKA_OPC=""; fi
# 页面下发时可覆盖 IKE/ESP 算法；默认值保持与模板旧值一致。
if [ -z "$IKE_PROPOSALS" ]; then
  IKE_PROPOSALS="aes256-sha256-modp1024,aes256-sha1-modp1024,aes256-sha256-ecp256,aes256-sha256-modp2048,aes256-sha1-modp2048"
fi
if [ -z "$ESP_PROPOSALS" ]; then
  ESP_PROPOSALS="aes256-sha256,aes256-sha1,aes128-sha256,3des-sha1,aes256-sha256-modp1024,aes256-sha1-modp1024,aes128-sha256-modp1024,aes256gcm16-ecp256,aes256-sha256-modp2048,aes128-sha256-modp2048"
fi
case "$IKE_PROPOSALS$ESP_PROPOSALS" in
  *[!a-z0-9,-]*) echo "IKE/ESP 算法只允许小写字母、数字、连字符和逗号" >&2; exit 2 ;;
esac
if [ -z "$EAP_PASSWORD" ]; then EAP_PASSWORD=""; fi
if [ -z "$RADIUS_SERVER" ];   then RADIUS_SERVER=""; fi
if [ -z "$RADIUS_SECRET" ];   then RADIUS_SECRET=""; fi
if [ -z "$RADIUS_AUTH_PORT" ]; then RADIUS_AUTH_PORT="1812"; fi
if [ -z "$RADIUS_ACCT_PORT" ]; then RADIUS_ACCT_PORT="1813"; fi
if [ -z "$POOL_CIDR" ];  then POOL_CIDR="10.98.0.0/24"; fi
if [ -z "$POOL_ADDRS" ]; then
  # 默认 .2 排到 .254(首个地址留给网关虚拟口); 也可直接用 POOL_ADDRS 覆盖
  _pool_net3=$(printf '%s' "$POOL_CIDR" | cut -d/ -f1 | cut -d. -f1-3)
  POOL_ADDRS="$_pool_net3.2-$_pool_net3.254"
fi
if [ -z "$SOFT_SIM_DIR" ]; then SOFT_SIM_DIR="$CERT_DIR/sim"; fi

case "$MODE" in
  initiator|responder|both) ;;
  *) echo "MODE 只能是 initiator|responder|both, 收到的是: $MODE" >&2; exit 2 ;;
esac

case "$AUTH" in
  psk|cert|eap-aka|eap-tls|eap-mschapv2|eap-radius) ;;
  *) echo "AUTH 只能是 psk|cert|eap-aka|eap-tls|eap-mschapv2|eap-radius, 收到的是: $AUTH" >&2; exit 2 ;;
esac

# EAP-TLS 的 EAP 身份不填就沿用本端 ID(证书 CN 通常也是它)
if [ "$AUTH" = "eap-tls" ] && [ -z "$EAP_ID" ]; then EAP_ID="$LOCAL_ID"; fi

# 角色 x 认证 的硬限制: 不合法就当场拒绝, 别等配好了才发现跑不通
case "$AUTH" in
  eap-tls|eap-mschapv2)
    [ "$MODE" = "initiator" ] || {
      echo "AUTH=$AUTH 只能配 MODE=initiator: 网关在这两种认证里都是 EAP 客户端。" >&2
      echo "要让别人连进来(EAP 服务端), 用 AUTH=cert 或 AUTH=eap-radius。" >&2
      exit 2
    }
    ;;
  eap-aka)
    [ "$MODE" = "initiator" ] || {
      echo "AUTH=eap-aka 只能配 MODE=initiator: 网关只做 EAP-AKA 客户端。" >&2
      echo "服务端 AKA 需要 USIM 卡/签约库, 现成 FreeRADIUS 也不带 rlm_eap_aka。" >&2
      echo "想让别人连进来, 用 AUTH=cert 或 AUTH=eap-radius。" >&2
      exit 2
    }
    ;;
  eap-radius)
    [ "$MODE" = "responder" ] || [ "$MODE" = "both" ] || {
      echo "AUTH=eap-radius 只能配 MODE=responder|both: 它是服务端认证。" >&2
      echo "想主动连出去, 用 AUTH=cert 或 AUTH=eap-aka。" >&2
      exit 2
    }
    ;;
esac

# 镜像模式: IMAGE_ROOT=<rootfs 树> 时只往树里落文件, 不加载模块/不起服务。
# 用途: bake-rootfs.sh 阶段之后想改隧道参数(换 REMOTE_GW/网段/认证), 不必上板。
if [ -n "$IMAGE_ROOT" ]; then
  [ -d "$IMAGE_ROOT" ] || { echo "IMAGE_ROOT 不存在: $IMAGE_ROOT" >&2; exit 2; }
  TGT=$(cd "$IMAGE_ROOT" && pwd)
  [ -n "$KREL" ] || KREL=6.12.69
  SWAN_DIR=$TGT/etc/swanctl
  CHARON_D_DIR=$TGT/etc/strongswan.d/charon
  SWAN_PLUGINS=$TGT/usr/lib/ipsec/plugins
  MOD_DIR=$TGT/lib/modules/$KREL/extra
  CERT_DIR=$TGT/etc/swanctl
  LOCAL_CERT=$CERT_DIR/x509/gateway.pem
  LOCAL_KEY=$CERT_DIR/private/gateway.key
  CA_CERT=$CERT_DIR/x509ca/ca.pem
  SOFT_SIM_DIR=$CERT_DIR/sim
  echo "== 镜像模式: 目标 $TGT (只落文件)"
elif [ -n "$SWAN_DIR" ]; then
  # 这三个可以来自环境变量(测试时指到临时目录); 生产就是默认值
  [ -n "$CHARON_D_DIR" ] || CHARON_D_DIR=/etc/strongswan.d/charon
  [ -n "$SWAN_PLUGINS" ] || SWAN_PLUGINS=/usr/lib/ipsec/plugins
  MOD_DIR=/lib/modules/$(uname -r)/extra
else
  SWAN_DIR=/etc/swanctl
  # 缺陷#14: charon 只读 /etc/strongswan.d/charon/*.conf, 不读 $SWAN_DIR/strongswan.d/charon
  [ -n "$CHARON_D_DIR" ] || CHARON_D_DIR=/etc/strongswan.d/charon
  [ -n "$SWAN_PLUGINS" ] || SWAN_PLUGINS=/usr/lib/ipsec/plugins
  MOD_DIR=/lib/modules/$(uname -r)/extra
fi

ok()   { echo "  [OK]   $*"; }
info() { echo "  [--]   $*"; }
warn() { echo "  [WARN] $*"; }
die()  { echo "  [FAIL] $*" >&2; exit 1; }
run()  { if [ "$DRY_RUN" = "1" ]; then echo "  [dry]  $*"; else "$@"; fi; }
step() { echo; echo "== $* =="; }

DEPMOD_CONF_LINE="search extra updates ubuntu built-in"
ensure_depmod_conf() {
  local d
  if [ -n "$IMAGE_ROOT" ]; then d=$TGT/etc/depmod.d; else d=/etc/depmod.d; fi
  if [ "$DRY_RUN" = "1" ]; then echo "  [dry]  write $d/gateway.conf"; return 0; fi
  mkdir -p "$d"
  printf '%s\n' "$DEPMOD_CONF_LINE" > "$d/gateway.conf"
  chmod 644 "$d/gateway.conf"
  info "已写 $d/gateway.conf (extra 优先于 built-in)"
}

need_root() { [ "$(id -u)" = "0" ] || die "请用 root 跑: sudo bash install-ipsec.sh"; }

# ------------------------------------------------------------
# 1) 内核模块: XFRM 核心是内置的, 缺的是 esp4/authenc 这些
# ------------------------------------------------------------
load_modules() {
  step "1/8 加载 IPsec 内核模块"
  local mm
  if [ -n "$IMAGE_ROOT" ]; then
    # 镜像模式: 只把 .ko 放进 extra/ 并写开机自加载清单
    local n=0
    if [ -n "$MOD_SRC" ] && [ -d "$MOD_SRC" ]; then
      run mkdir -p "$MOD_DIR"
      for mm in $(cd "$MOD_SRC" && ls *.ko 2>/dev/null); do
        run cp -f "$MOD_SRC/$mm" "$MOD_DIR/"
        n=$((n+1))
      done
      ok "拷入 $n 个 .ko -> $MOD_DIR"
    fi
    local mld=$TGT/etc/modules-load.d/ipsec.conf
    local want=""
    for mm in esp4 ah4 esp6 ah6 authenc seqiv xcbc xt_esp iptable_filter; do
      [ -f "$MOD_DIR/$mm.ko" ] && want="$want$mm\n"
    done
    if [ "$DRY_RUN" = "1" ]; then
      echo "  [dry]  write $mld"
    else
      run mkdir -p "$TGT/etc/modules-load.d"
      printf '%b' "$want" > "$mld"
      chmod 644 "$mld"
    fi
    ok "已写 $mld (镜像开机自加载)"
    ensure_depmod_conf
    info "镜像模式不跑 depmod/modprobe, 由 bake-rootfs.sh 的 P4 负责; gateway.conf 已确保"
    return 0
  fi
  if [ -n "$MOD_SRC" ] && [ -d "$MOD_SRC" ]; then
    run mkdir -p "$MOD_DIR"
    for mm in $(cd "$MOD_SRC" && ls *.ko 2>/dev/null); do
      run cp -f "$MOD_SRC/$mm" "$MOD_DIR/"
      info "拷贝 $mm -> $MOD_DIR/"
    done
  fi
  ensure_depmod_conf
  if ls "$MOD_DIR"/*.ko >/dev/null 2>&1; then
    run depmod -a "$(uname -r)"
  fi
  for mm in authenc seqiv xcbc esp4 ah4 esp6 ah6 xt_esp iptable_filter; do
    if modprobe -q "$mm" 2>/dev/null; then
      ok "$mm"
    else
      warn "$mm 未加载(可能内核没编, 或用不到)"
    fi
  done
  krel=$(uname -r)
  vm=$(modinfo -F vermagic esp4 2>/dev/null | awk '{print $1}')
  if [ -z "$vm" ]; then
    warn "modinfo 取不到 esp4 vermagic(modules.dep.bin 可能没收录 extra, 试 sudo depmod -a)"
  elif [ "$vm" != "$krel" ]; then
    warn "esp4 vermagic=$vm != $krel(模块与内核不匹配)"
  else
    ok "esp4 vermagic 与内核一致: $vm"
  fi
  # 开机自加载: reboot 后 charon 起来前模块就得在, 否则 SA 建不起来(P0-23)
  # 只写 extra/ 里确实存在的模块, 免得开机时报一堆 Module not found
  local mld=/etc/modules-load.d/ipsec.conf
  local want=""
  local cnt=0
  for mm in esp4 ah4 esp6 ah6 authenc seqiv xcbc xt_esp iptable_filter; do
    if [ -f "$MOD_DIR/$mm.ko" ]; then
      want="$want$mm\n"
      cnt=$((cnt+1))
    fi
  done
  if [ "$cnt" -gt 0 ]; then
    if [ "$DRY_RUN" = "1" ]; then
      echo "  [dry]  write $mld ($cnt 项)"
    else
      run mkdir -p /etc/modules-load.d
      printf '%b' "$want" > "$mld"
      chmod 644 "$mld"
    fi
    info "已写 $mld ($cnt 项), reboot 后自动加载"
  else
    info "extra/ 下没有 .ko, 跳过 modules-load.d(用内核自带模块时不需要)"
  fi
  if ! lsmod | grep -q '^esp4'; then
    warn "esp4 未加载 —— 这是 IPv4 IPsec 的必需模块"
    warn "处理: 把新编的 esp4.ko/authenc.ko/seqiv.ko/xcbc.ko 放进一个目录, 再跑:"
    warn "      sudo MOD_SRC=/root/ipsec-ko bash install-ipsec.sh"
    return 1
  fi
  return 0
}

# ------------------------------------------------------------
# 2) 软件包: charon-systemd + swanctl; 非 PSK 认证还要 EAP 插件包
# ------------------------------------------------------------
install_pkgs() {
  step "2/8 检查 strongSwan"
  if [ -n "$IMAGE_ROOT" ]; then
    info "镜像模式: strongSwan 等包由 bake-rootfs.sh P3 固化, 这里不装"
    if [ -x "$TGT/usr/sbin/charon-systemd" ] || [ -f "$TGT/usr/lib/ipsec/charon-systemd" ]; then
      ok "镜像里已有 charon-systemd"
    else
      warn "镜像里没看到 charon-systemd, 确认 packages.list 装过"
    fi
    return 0
  fi
  local extra=""
  if [ "$AUTH" != "psk" ]; then
    extra="libcharon-extra-plugins"
  fi
  if command -v swanctl >/dev/null 2>&1; then
    ok "swanctl 已安装: $(swanctl --version 2>/dev/null | head -1)"
    if [ -n "$extra" ] && [ ! -f "$SWAN_PLUGINS/libstrongswan-eap-tls.so" ]; then
      info "缺 $extra(EAP 插件), 开始补装"
      run apt-get install -y "$extra" || warn "补装失败, 手工: apt-get install -y $extra"
    fi
    return 0
  fi
  info "未装, 开始 apt 安装(需要能上外网)"
  run apt-get update -qq || warn "apt update 失败, 继续试装"
  run apt-get install -y strongswan strongswan-swanctl charon-systemd $extra \
    || die "安装失败。可换国内源或手动装 .deb"
  command -v swanctl >/dev/null 2>&1 || die "装完仍没有 swanctl 命令"
  ok "安装完成"
}

# ------------------------------------------------------------
# 3) 认证方式的前置条件: 缺什么现在就说, 别等 charon 起不来
# ------------------------------------------------------------
check_auth_env() {
  step "3/8 校验认证方式 (AUTH=$AUTH)"
  local perm cm km
  case "$AUTH" in
    psk)
      ok "PSK: 两端共用一串密钥, 配置最简单, 适合先打通"
      ;;

    cert)
      [ -s "$LOCAL_CERT" ] || die "缺本端证书 $LOCAL_CERT(没有就: sudo bash gen-certs.sh)"
      [ -s "$LOCAL_KEY" ]  || die "缺本端私钥 $LOCAL_KEY"
      [ -s "$CA_CERT" ]    || die "缺 CA 证书 $CA_CERT(对端证书要靠它校验)"
      perm=$(stat -c '%a' "$LOCAL_KEY" 2>/dev/null)
      if [ "$perm" = "600" ]; then
        ok "私钥权限 600: $LOCAL_KEY"
      else
        warn "私钥权限是 $perm, 应为 600: chmod 600 $LOCAL_KEY"
      fi
      if command -v openssl >/dev/null 2>&1; then
        if openssl x509 -in "$LOCAL_CERT" -noout -checkend 2592000 >/dev/null 2>&1; then
          ok "证书 30 天内不会过期"
        else
          warn "证书已过期或 30 天内过期, 看: openssl x509 -in $LOCAL_CERT -noout -dates"
        fi
        cm=$(openssl x509 -noout -modulus -in "$LOCAL_CERT" 2>/dev/null | openssl sha256 2>/dev/null)
        km=$(openssl rsa -noout -modulus -in "$LOCAL_KEY" 2>/dev/null | openssl sha256 2>/dev/null)
        if [ -n "$cm" ] && [ "$cm" = "$km" ]; then
          ok "证书与私钥匹配"
        else
          info "证书/私钥匹配性未确认(EC 密钥没有 modulus, 属正常); 连不上时先查这里"
        fi
      else
        warn "没有 openssl, 跳过证书有效期/匹配性检查"
      fi
      ;;

    eap-aka)
      [ -f "$SWAN_PLUGINS/libstrongswan-eap-aka.so" ] \
        || die "缺 eap-aka 插件: apt-get install -y libcharon-extra-plugins"
      ok "eap-aka 插件在: $SWAN_PLUGINS/libstrongswan-eap-aka.so"
      if [ -f "$SWAN_PLUGINS/libstrongswan-eap-sim-pcsc.so" ]; then
        ok "USIM 读卡器后端在(eap-sim-pcsc)"
      elif ls "$SWAN_PLUGINS"/libstrongswan-*3gpp*.so >/dev/null 2>&1; then
        ok "软 SIM 后端在(eap-aka-3gpp)"
      else
        die "没有 SIM 提供者(provider) —— 光有 eap-aka 骨架跑不了 AKA。先编软 SIM 后端: sudo bash build-aka-provider.sh"
      fi
      if [ -n "$EAP_ID" ]; then
        ok "EAP 身份(IMSI): $EAP_ID"
      else
        die "AUTH=eap-aka 必须给 EAP_ID(=IMSI, 软 SIM 的 secrets 用它当 id)"
      fi
      [ -s "$CA_CERT" ] || die "EAP-AKA 仍要校验服务端证书: 缺 $CA_CERT"
      ;;

    eap-tls)
      [ -f "$SWAN_PLUGINS/libstrongswan-eap-tls.so" ] \
        || die "缺 eap-tls 插件: apt-get install -y libcharon-extra-plugins"
      ok "eap-tls 插件在: $SWAN_PLUGINS/libstrongswan-eap-tls.so"
      [ -s "$LOCAL_CERT" ] || die "EAP-TLS 需要客户端证书: 缺 $LOCAL_CERT(没有就 sudo bash gen-certs.sh)"
      [ -s "$LOCAL_KEY" ]  || die "EAP-TLS 需要客户端私钥: 缺 $LOCAL_KEY"
      [ -s "$CA_CERT" ]    || die "EAP-TLS 要校验服务端证书: 缺 $CA_CERT"
      ok "客户端证书/私钥/CA 齐: $LOCAL_CERT"
      info "EAP 身份: $EAP_ID (证书 CN 里最好也有它, 否则对端可能拒)"
      ;;

    eap-mschapv2)
      [ -f "$SWAN_PLUGINS/libstrongswan-eap-mschapv2.so" ] \
        || die "缺 eap-mschapv2 插件(发行版不打包): 先 sudo bash build-aka-provider.sh"
      ok "eap-mschapv2 插件在: $SWAN_PLUGINS/libstrongswan-eap-mschapv2.so"
      [ -n "$EAP_ID" ] || die "AUTH=eap-mschapv2 需要 EAP_ID(=账号名)"
      ok "账号名: $EAP_ID"
      [ -s "$CA_CERT" ] || die "EAP-MSCHAPv2 仍要校验服务端证书: 缺 $CA_CERT"
      ;;

    eap-radius)
      [ -f "$SWAN_PLUGINS/libstrongswan-eap-radius.so" ] \
        || die "缺 eap-radius 插件: apt-get install -y libcharon-extra-plugins"
      [ -n "$RADIUS_SERVER" ] || die "AUTH=eap-radius 需要 RADIUS_SERVER(后端 RADIUS 地址)"
      [ -n "$RADIUS_SECRET" ] || die "AUTH=eap-radius 需要 RADIUS_SECRET(与 RADIUS 的共享密钥)"
      [ -s "$LOCAL_CERT" ]    || die "EAP 服务端也要证书: 缺 $LOCAL_CERT(没有就: sudo bash gen-certs.sh)"
      [ -s "$LOCAL_KEY" ]     || die "缺服务器私钥 $LOCAL_KEY"
      ok "eap-radius 插件在, 后端 $RADIUS_SERVER:$RADIUS_AUTH_PORT"
      info "RADIUS 里要能终结你选的 EAP 方法: EAP-TLS/EAP-TTLS/PEAP-MSCHAPv2/EAP-SIM 现成可用,"
      info "EAP-AKA 不行 —— 上游 FreeRADIUS 3 就没有 rlm_eap_aka(实测 v3.0.x 源码目录)"
      ;;
  esac
}

# ------------------------------------------------------------
# 4) 渲染 swanctl 配置
# ------------------------------------------------------------
render_tpl() {
  # render_tpl <模板> <输出> <1=还要替换 @REMOTE_GW@>
  local tpl="$1" out="$2" with_gw="$3"
  [ -f "$tpl" ] || die "找不到模板 $tpl"
  if [ "$DRY_RUN" = "1" ]; then
    echo "  [dry]  sed 渲染 $tpl -> $out"
    return 0
  fi
  if [ "$with_gw" = "1" ]; then
    sed -e "s|@LOCAL_NET@|$LOCAL_NET|g" \
        -e "s|@REMOTE_NET@|$REMOTE_NET|g" \
        -e "s|@POOL_CIDR@|$POOL_CIDR|g" \
        -e "s|@POOL_ADDRS@|$POOL_ADDRS|g" \
        -e "s|@REMOTE_GW@|$REMOTE_GW|g" \
        -e "s|@LOCAL_ID@|$LOCAL_ID|g" \
        -e "s|@REMOTE_ID@|$REMOTE_ID|g" \
        -e "s|@IKE_PROPOSALS@|$IKE_PROPOSALS|g" \
        -e "s|@ESP_PROPOSALS@|$ESP_PROPOSALS|g" \
        "$tpl" > "$out"
  else
    sed -e "s|@LOCAL_NET@|$LOCAL_NET|g" \
        -e "s|@REMOTE_NET@|$REMOTE_NET|g" \
        -e "s|@POOL_CIDR@|$POOL_CIDR|g" \
        -e "s|@POOL_ADDRS@|$POOL_ADDRS|g" \
        -e "s|@LOCAL_ID@|$LOCAL_ID|g" \
        -e "s|@REMOTE_ID@|$REMOTE_ID|g" \
        -e "s|@IKE_PROPOSALS@|$IKE_PROPOSALS|g" \
        -e "s|@ESP_PROPOSALS@|$ESP_PROPOSALS|g" \
        "$tpl" > "$out"
  fi
  chmod 644 "$out"
}

render_file() {
  # render_file <模板> <输出> <占位符名 值> ...  (任意个)
  local tpl="$1" out="$2"
  shift 2
  [ -f "$tpl" ] || die "找不到模板 $tpl"
  if [ "$DRY_RUN" = "1" ]; then
    echo "  [dry]  sed 渲染 $tpl -> $out"
    return 0
  fi
  local s="$out.sed"
  : > "$s"
  while [ $# -gt 0 ]; do
    printf 's|@%s@|%s|g\n' "$1" "$2" >> "$s"
    shift 2
  done
  sed -f "$s" "$tpl" > "$out" || { rm -f "$s"; die "渲染失败: $tpl"; }
  rm -f "$s"
  chmod 644 "$out"
}

# ------------------------------------------------------------
# 把本次实际使用的认证方式写回 config.yaml 的 vpn.auth
# 镜像里该字段是打包时的默认值(长期写死 psk), 不回写的话遥测 vpn.auth
# 永远显示 psk, 与板上真实认证方式不符(踩过一次: 证书隧道却报 psk)
# ------------------------------------------------------------
write_back_auth() {
  local cfg="/etc/gateway/config.yaml"
  if [ -n "$IMAGE_ROOT" ]; then
    cfg="$IMAGE_ROOT/etc/gateway/config.yaml"
  fi
  if [ ! -f "$cfg" ]; then
    warn "没有 $cfg, 跳过 vpn.auth 回写"
    return 0
  fi
  if grep -q "^[[:space:]]*auth:[[:space:]]*$AUTH[[:space:]]*$" "$cfg"; then
    ok "config.yaml 的 vpn.auth 已是 $AUTH"
    return 0
  fi
  if [ "$DRY_RUN" = "1" ]; then
    echo "  [dry] 回写 vpn.auth=$AUTH -> $cfg"
    return 0
  fi
  if awk -v a="$AUTH" '
      /^vpn:/ { invpn = 1; print; next }
      invpn && /^[^[:space:]#]/ { invpn = 0 }
      invpn && /^[[:space:]]+auth:/ { sub(/auth:[[:space:]]*[^[:space:]#]*/, "auth: " a); print; next }
      { print }
    ' "$cfg" > "$cfg.tmp" && mv -f "$cfg.tmp" "$cfg"; then
    chmod 600 "$cfg" 2>/dev/null || true
    ok "config.yaml 的 vpn.auth 已回写为 $AUTH"
  else
    warn "回写 vpn.auth 失败(配置未改), 可手工改 $cfg"
  fi
}

render_conf() {
  step "4/8 生成 swanctl 配置 (MODE=$MODE, AUTH=$AUTH)"
  local dir="$SWAN_DIR/conf.d"
  local f_init="$dir/gateway.conf"
  local f_resp="$dir/gateway-responder.conf"
  local f_cert="$dir/gateway-cert.conf"
  local f_certr="$dir/gateway-cert-responder.conf"
  local f_aka="$dir/gateway-eap-aka.conf"
  local f_eap="$dir/gateway-eap.conf"
  local f_aka_sec="$dir/gateway-eap-aka-secrets.conf"
  local f_tls="$dir/gateway-eap-tls.conf"
  local f_msch="$dir/gateway-eap-mschapv2.conf"
  local f_msch_sec="$dir/gateway-eap-mschapv2-secrets.conf"
  run mkdir -p "$dir"

  # REMOTE_GW 只有"要主动连出去"时才必需(PSK/证书只在 initiator|both 时需要)
  if [ "$AUTH" = "psk" ] || [ "$AUTH" = "cert" ]; then
    case "$MODE" in
      initiator) [ -n "$REMOTE_GW" ] || die "MODE=initiator 需要 REMOTE_GW(对端公网 IP)" ;;
      both)      [ -n "$REMOTE_GW" ] || die "MODE=both 需要 REMOTE_GW(对端公网 IP)" ;;
    esac
  fi
  case "$AUTH" in
    eap-aka|eap-tls|eap-mschapv2)
      [ -n "$REMOTE_GW" ] || die "AUTH=$AUTH 需要 REMOTE_GW(对端公网 IP 或主机名)"
      ;;
  esac

  if [ "$AUTH" = "psk" ]; then
    if [ "$MODE" = "initiator" ] || [ "$MODE" = "both" ]; then
      render_tpl "$HERE/swanctl.conf.tpl" "$f_init" 1
      ok "发起方配置: $f_init (remote_addrs=$REMOTE_GW)"
    elif [ -f "$f_init" ]; then
      run rm -f "$f_init"
      info "已清掉旧发起方配置: $f_init (切角色不能留旧文件)"
    fi
    if [ "$MODE" = "responder" ] || [ "$MODE" = "both" ]; then
      render_tpl "$HERE/swanctl-responder.conf.tpl" "$f_resp" 0
      ok "响应方配置: $f_resp (remote_addrs=%any, start_action=none, 等对端发起)"
    elif [ -f "$f_resp" ]; then
      run rm -f "$f_resp"
      info "已清掉旧响应方配置: $f_resp"
    fi
  fi

  if [ "$AUTH" = "cert" ]; then
    # Windows 原生 IKEv2 客户端把证书 Subject DN 当作 IKE 身份(CN=peer@plant),
    # 不会发裸 CN。responder 的 remote.id 若写成 peer@plant, charon 日志会报
    # "no matching peer config found"。这里只告警, 不改用户显式配置。
    if [ "$MODE" = "responder" ] && [ "$REMOTE_ID" != "%any" ] && [ "${REMOTE_ID#CN=}" = "$REMOTE_ID" ]; then
      warn "REMOTE_ID=$REMOTE_ID 不是证书 Subject DN; 若对端是 Windows 原生客户端, 请设 REMOTE_ID='CN=peer@plant', 否则会 no matching peer config"
    fi
    case "$MODE" in
      initiator|both)
        render_file "$HERE/swanctl-cert.conf.tpl" "$f_cert" \
          CONN_NAME "gateway-cert" REMOTE_ADDRS "$REMOTE_GW" \
          START_ACTION "trap" CLOSE_ACTION "trap" \
          LOCAL_NET "$LOCAL_NET" REMOTE_NET "$REMOTE_NET" \
          POOL_ADDRS "$POOL_ADDRS" POOL_CIDR "$POOL_CIDR" \
          LOCAL_ID "$LOCAL_ID" REMOTE_ID "$REMOTE_ID" \
          LOCAL_CERT "$LOCAL_CERT" CA_CERT "$CA_CERT" \
          IKE_PROPOSALS "$IKE_PROPOSALS" ESP_PROPOSALS "$ESP_PROPOSALS"
        ok "证书发起方配置: $f_cert (remote_addrs=$REMOTE_GW)"
        ;;
    esac
    case "$MODE" in
      responder|both)
        render_file "$HERE/swanctl-cert.conf.tpl" "$f_certr" \
          CONN_NAME "gateway-cert-responder" REMOTE_ADDRS "%any" \
          START_ACTION "none" CLOSE_ACTION "none" \
          LOCAL_NET "$LOCAL_NET" REMOTE_NET "$REMOTE_NET" \
          POOL_ADDRS "$POOL_ADDRS" POOL_CIDR "$POOL_CIDR" \
          LOCAL_ID "$LOCAL_ID" REMOTE_ID "$REMOTE_ID" \
          LOCAL_CERT "$LOCAL_CERT" CA_CERT "$CA_CERT" \
          IKE_PROPOSALS "$IKE_PROPOSALS" ESP_PROPOSALS "$ESP_PROPOSALS"
        ok "证书响应方配置: $f_certr (remote_addrs=%any, 等对端连入)"
        ;;
    esac
  fi

  if [ "$AUTH" = "eap-aka" ]; then
    render_file "$HERE/swanctl-eap-aka.conf.tpl" "$f_aka" \
      REMOTE_GW "$REMOTE_GW" LOCAL_NET "$LOCAL_NET" REMOTE_NET "$REMOTE_NET" \
      LOCAL_ID "$LOCAL_ID" REMOTE_ID "$REMOTE_ID" \
      EAP_ID "$EAP_ID" CA_CERT "$CA_CERT" \
      IKE_PROPOSALS "$IKE_PROPOSALS" ESP_PROPOSALS "$ESP_PROPOSALS"
    ok "EAP-AKA 客户端配置: $f_aka (eap_id=$EAP_ID)"
  fi

  if [ "$AUTH" = "eap-tls" ]; then
    render_file "$HERE/swanctl-eap-tls.conf.tpl" "$f_tls" \
      REMOTE_GW "$REMOTE_GW" LOCAL_NET "$LOCAL_NET" REMOTE_NET "$REMOTE_NET" \
      LOCAL_CERT "$LOCAL_CERT" CA_CERT "$CA_CERT" \
      EAP_ID "$EAP_ID" REMOTE_ID "$REMOTE_ID"
    ok "EAP-TLS 客户端配置: $f_tls (eap_id=$EAP_ID, 证书 $LOCAL_CERT)"
  fi

  if [ "$AUTH" = "eap-mschapv2" ]; then
    render_file "$HERE/swanctl-eap-mschapv2.conf.tpl" "$f_msch" \
      REMOTE_GW "$REMOTE_GW" LOCAL_NET "$LOCAL_NET" REMOTE_NET "$REMOTE_NET" \
      CA_CERT "$CA_CERT" EAP_ID "$EAP_ID" REMOTE_ID "$REMOTE_ID"
    ok "EAP-MSCHAPv2 客户端配置: $f_msch (账号 $EAP_ID)"
  fi

  if [ "$AUTH" = "eap-radius" ]; then
    render_file "$HERE/swanctl-eap-server.conf.tpl" "$f_eap" \
      LOCAL_NET "$LOCAL_NET" POOL_CIDR "$POOL_CIDR" POOL_ADDRS "$POOL_ADDRS" \
      LOCAL_ID "$LOCAL_ID" LOCAL_CERT "$LOCAL_CERT" CA_CERT "$CA_CERT"
    ok "EAP 服务端配置: $f_eap (remote.auth=eap-radius, 虚拟 IP 段 $POOL_CIDR)"
  fi

  # 换认证方式时必须清掉其他认证的配置: 留着就会被 --load-all 一起加载,
  # 表现为"明明改了认证, 行为还是旧的"(和切角色是同一类坑)
  if [ "$AUTH" != "psk" ]; then
    for f in "$f_init" "$f_resp"; do
      if [ -f "$f" ]; then
        run rm -f "$f"
        info "清掉不属于 AUTH=$AUTH 的旧配置: $(basename "$f")"
      fi
    done
  fi
  if [ "$AUTH" != "cert" ]; then
    for f in "$f_cert" "$f_certr"; do
      if [ -f "$f" ]; then
        run rm -f "$f"
        info "清掉不属于 AUTH=$AUTH 的旧配置: $(basename "$f")"
      fi
    done
  fi
  if [ "$AUTH" != "eap-aka" ] && [ -f "$f_aka" ]; then
    run rm -f "$f_aka"
    info "清掉旧 EAP-AKA 配置: gateway-eap-aka.conf"
  fi
  if [ "$AUTH" != "eap-aka" ] && [ -f "$f_aka_sec" ]; then
    run rm -f "$f_aka_sec"
    info "清掉旧 EAP-AKA 密钥文件: gateway-eap-aka-secrets.conf"
  fi
  if [ "$AUTH" != "eap-tls" ] && [ -f "$f_tls" ]; then
    run rm -f "$f_tls"
    info "清掉旧 EAP-TLS 配置: gateway-eap-tls.conf"
  fi
  if [ "$AUTH" != "eap-mschapv2" ]; then
    for f in "$f_msch" "$f_msch_sec"; do
      if [ -f "$f" ]; then
        run rm -f "$f"
        info "清掉旧 EAP-MSCHAPv2 文件: $(basename "$f")"
      fi
    done
  fi
  if [ "$AUTH" != "eap-radius" ] && [ -f "$f_eap" ]; then
    run rm -f "$f_eap"
    info "清掉旧 EAP 服务端配置: gateway-eap.conf"
  fi

  ok "本端 LAN=$LOCAL_NET  对端 LAN=$REMOTE_NET  角色=$MODE  认证=$AUTH"
}

# ------------------------------------------------------------
# 5) 落认证相关的附属文件: PSK / 插件开关 / RADIUS 后端
# ------------------------------------------------------------
render_auth_extras() {
  step "5/8 落认证附属文件 (AUTH=$AUTH)"
  # charon 只读 <strongswan.conf 的 include 目录>/charon/*.conf; 夹具/子进程 source
  # 本函数块时不会执行主流程的默认值, 这里明确兜底, 免得拼出 "/99-xxx.conf" 写坏根目录
  [ -n "$CHARON_D_DIR" ] || die "CHARON_D_DIR 未设置(独立 source 函数块时必须显式指定 charon 配置目录)"
  case "$AUTH" in
    psk)
      local psk="$SWAN_DIR/psk.txt"
      if [ -s "$psk" ] && [ "$VPN_PSK_FORCE" != "1" ]; then
        ok "PSK 已存在, 不覆盖: $psk (需要轮换请设 VPN_PSK_FORCE=1)"
      elif [ -n "$VPN_PSK" ]; then
        if [ "$DRY_RUN" = "1" ]; then
          echo "  [dry]  写 $psk (内容来自 VPN_PSK, 不打印)"
        else
          printf '%s %%any : PSK "%s"\n' "$LOCAL_ID" "$VPN_PSK" > "$psk"
          if [ "$REMOTE_ID" != "%any" ]; then
            printf '%s %%any : PSK "%s"\n' "$REMOTE_ID" "$VPN_PSK" >> "$psk"
          fi
          chown root:root "$psk"
          chmod 600 "$psk"
        fi
        if [ "$REMOTE_ID" = "%any" ]; then
          ok "已写 $psk (权限 600, 只写本端一条: 对端 ID 是 %any, 不写通配身份)"
        else
          ok "已写 $psk (权限 600, 两条身份共用同一密钥)"
        fi
      else
        warn "没有 PSK: 既没有 $psk, 也没给 VPN_PSK"
        warn "手工建: 文件内容一行, 形如   $LOCAL_ID %any : PSK 你的长随机串"
        warn "然后 chmod 600 $psk, 对端写同一条(身份用对端自己的 ID)"
        return 1
      fi
      ;;

    cert)
      ok "证书认证不需要额外文件(证书/私钥已在 $CERT_DIR)"
      ;;

    eap-aka)
      # 软 SIM 需要两块东西: ①secrets 里的 K+OPc  ②打开 eap-aka 与 eap-aka-3gpp 插件
      local c="$CHARON_D_DIR/99-gateway-auth.conf"
      local sec="$SWAN_DIR/conf.d/gateway-eap-aka-secrets.conf"
      local imsi="$AKA_IMSI"
      [ -n "$imsi" ] || imsi="$EAP_ID"
      case "$imsi" in
        *[!0-9]*) die "IMSI 只能是数字, 收到的是: $imsi" ;;
      esac
      imsi_len=$(printf '%s' "$imsi" | wc -c)
      if [ "$imsi_len" -lt 14 ] || [ "$imsi_len" -gt 16 ]; then
        die "IMSI 应是 14~16 位数字, 现在是 $imsi_len 位: $imsi"
      fi
      ok "IMSI: $imsi (EAP 身份与 secrets 的 id 必须是同一个)"

      if [ -z "$AKA_K" ] && [ -z "$AKA_OPC" ]; then
        if [ -s "$sec" ] && grep -q 'secret = 0x' "$sec" 2>/dev/null; then
          ok "复用已有软 SIM 密钥: $sec"
        else
          die "缺 K/OPc: 传 AKA_K=<32位hex> AKA_OPC=<32位hex> (K 和 OPc 来自运营商/测试卡的开卡数据)"
        fi
      else
        case "$AKA_K$AKA_OPC" in
          *[!0-9a-fA-F]*) die "K/OPc 只能是十六进制字符 0-9a-f" ;;
        esac
        k_len=$(printf '%s' "$AKA_K" | wc -c)
        o_len=$(printf '%s' "$AKA_OPC" | wc -c)
        if [ "$k_len" != "32" ] || [ "$o_len" != "32" ]; then
          die "K 与 OPc 各要 32 位十六进制(=16 字节), 现在 K=$k_len 位, OPc=$o_len 位"
        fi
        if [ "$DRY_RUN" = "1" ]; then
          echo "  [dry]  写 $sec (secrets: eap-$imsi, secret = 0x<K><OPc>, 权限 600)"
        else
          run mkdir -p "$SWAN_DIR/conf.d"
          {
            echo "# 由 install-ipsec.sh 生成 —— EAP-AKA 软 SIM 的长期密钥"
            echo "# 这两行等价于 USIM 卡里的 K 和 OPc; 泄露 = 卡被克隆, 所以权限 600。"
            echo "secrets {"
            echo "    eap-$imsi {"
            echo "        id = $imsi"
            echo "        secret = 0x$AKA_K$AKA_OPC"
            echo "    }"
            echo "}"
          } > "$sec"
          chown root:root "$sec"
          chmod 600 "$sec"
          ok "已写软 SIM 密钥: $sec (id=$imsi, 权限 600, 密钥内容不打印)"
        fi
      fi

      has3gpp=0
      if ls "$SWAN_PLUGINS"/libstrongswan-*3gpp*.so >/dev/null 2>&1; then has3gpp=1; fi
      if [ "$DRY_RUN" = "1" ]; then
        echo "  [dry]  写 $c (eap-aka load=yes, eap-aka-3gpp=$has3gpp)"
      else
        run mkdir -p "$CHARON_D_DIR"
        {
          echo "# 由 install-ipsec.sh 生成 —— AUTH=eap-aka"
          echo "eap-aka {"
          echo "    load = yes"
          echo "}"
          if [ "$has3gpp" = "1" ]; then
            echo "eap-aka-3gpp {"
            echo "    load = yes"
            echo "}"
          fi
        } > "$c"
        chmod 644 "$c"
        ok "已打开插件: $c (eap-aka, 软SIM后端=$has3gpp)"
      fi
      if [ -d "$SOFT_SIM_DIR" ]; then
        if [ "$DRY_RUN" != "1" ]; then
          chmod 700 "$SOFT_SIM_DIR" 2>/dev/null
          find "$SOFT_SIM_DIR" -type f -exec chmod 600 {} \; 2>/dev/null
        fi
        ok "软 SIM 目录已收紧权限: $SOFT_SIM_DIR (700/600)"
      else
        info "没有软 SIM 目录 $SOFT_SIM_DIR (用真实 USIM 卡时不需要)"
      fi
      ;;

    eap-tls)
      # 插件发行版自带(默认就 load); 认证靠客户端证书, 不需要额外 secrets
      ok "EAP-TLS 用客户端证书: $LOCAL_CERT"
      info "私钥 $LOCAL_KEY, CA $CA_CERT 都已就位(gen-certs.sh 生成)"
      ;;

    eap-mschapv2)
      local c="$CHARON_D_DIR/99-gateway-auth.conf"
      local sec="$SWAN_DIR/conf.d/gateway-eap-mschapv2-secrets.conf"
      case "$EAP_PASSWORD" in
        *'"'*) die "EAP_PASSWORD 里不能有双引号(会破坏 secrets 语法)" ;;
      esac
      if [ -z "$EAP_PASSWORD" ]; then
        if [ -s "$sec" ] && grep -q 'secret = "' "$sec" 2>/dev/null; then
          ok "复用已有账号密码: $sec"
        else
          die "缺 EAP_PASSWORD: 传 EAP_PASSWORD='账号密码'(写进 secrets, 权限 600)"
        fi
      else
        if [ "$DRY_RUN" = "1" ]; then
          echo "  [dry]  写 $sec (secrets: eap-$EAP_ID, secret = <password>, 权限 600)"
        else
          run mkdir -p "$SWAN_DIR/conf.d"
          {
            echo "# 由 install-ipsec.sh 生成 —— EAP-MSCHAPv2 账号密码"
            echo "# 明文密码, 权限 600; 对端就拿它做 MSCHAPv2 校验"
            echo "secrets {"
            echo "    eap-$EAP_ID {"
            echo "        id = $EAP_ID"
            echo "        secret = \"$EAP_PASSWORD\""
            echo "    }"
            echo "}"
          } > "$sec"
          chown root:root "$sec" 2>/dev/null || true
          chmod 600 "$sec" 2>/dev/null || true
          ok "已写账号密码: $sec (权限 600, 内容不打印)"
        fi
      fi
      if [ "$DRY_RUN" = "1" ]; then
        echo "  [dry]  写 $c (eap-mschapv2 load=yes)"
      else
        run mkdir -p "$CHARON_D_DIR"
        {
          echo "# 由 install-ipsec.sh 生成 —— AUTH=eap-mschapv2"
          echo "eap-mschapv2 {"
          echo "    load = yes"
          echo "}"
        } > "$c"
        chmod 644 "$c" 2>/dev/null || true
        ok "已打开 eap-mschapv2 插件: $c"
      fi
      ;;

    eap-radius)
      local c="$CHARON_D_DIR/99-gateway-auth.conf"
      if [ "$DRY_RUN" = "1" ]; then
        echo "  [dry]  写 $c (eap-radius 后端 $RADIUS_SERVER)"
        return 0
      fi
      run mkdir -p "$CHARON_D_DIR"
      {
        echo "# 由 install-ipsec.sh 生成 —— AUTH=eap-radius"
        echo "eap-radius {"
        echo "    load = yes"
        echo "    servers {"
        echo "        radius-1 {"
        echo "            address = $RADIUS_SERVER"
        echo "            secret = \"$RADIUS_SECRET\""
        echo "            auth_port = $RADIUS_AUTH_PORT"
        echo "            acct_port = $RADIUS_ACCT_PORT"
        echo "        }"
        echo "    }"
        echo "}"
      } > "$c"
      chmod 600 "$c"
      ok "已写 RADIUS 后端配置: $c (含共享密钥, 权限 600)"
      ;;
  esac
  return 0
}

# ------------------------------------------------------------
# 6) 内核网络参数 (ip_forward / rp_filter)
# ------------------------------------------------------------
apply_sysctl() {
  step "6/8 落 sysctl 参数"
  local src="$HERE/sysctl-ipsec.conf"
  if [ -n "$IMAGE_ROOT" ]; then
    if [ -f "$src" ]; then
      run mkdir -p "$TGT/etc/sysctl.d"
      run cp -f "$src" "$TGT/etc/sysctl.d/99-gateway-ipsec.conf"
      ok "写 $TGT/etc/sysctl.d/99-gateway-ipsec.conf"
    else
      warn "缺 $src, 镜像里不会带 IPsec sysctl"
    fi
    info "镜像模式不跑 sysctl -w(板子开机由 systemd-sysctl 套用)"
    return 0
  fi
  if [ -f "$src" ]; then
    run cp -f "$src" /etc/sysctl.d/99-gateway-ipsec.conf
  fi
  run sysctl -q -w net.ipv4.ip_forward=1
  run sysctl -q -w net.ipv4.conf.all.rp_filter=2
  run sysctl -q -w net.ipv4.conf.default.rp_filter=2
  if [ "$DRY_RUN" != "1" ]; then
    info "ip_forward=$(cat /proc/sys/net/ipv4/ip_forward) all.rp_filter=$(cat /proc/sys/net/ipv4/conf/all/rp_filter)"
  fi
  ok "sysctl 完成"
}

# ------------------------------------------------------------
# 7) 防火墙: NAT 必须豁免隧道流量
# ------------------------------------------------------------
apply_firewall() {
  step "7/8 防火墙: NAT 豁免 + 转发放行"
  if [ -n "$IMAGE_ROOT" ]; then
    # 镜像模式: 只改 etc/iptables/rules.v4, 板子开机由 netfilter-persistent 套用
    local rf=$TGT/etc/iptables/rules.v4
    if [ ! -f "$rf" ]; then
      warn "镜像里没有 $rf, 跳过(先确认 bake-rootfs.sh P7 跑过)"
      return 0
    fi
    run mkdir -p "$TGT/etc/iptables"
    if grep -q -- "-s $LOCAL_NET -d $REMOTE_NET -j RETURN" "$rf"; then
      ok "rules.v4 已有 NAT 豁免"
    elif [ "$DRY_RUN" = "1" ]; then
      echo "  [dry]  往 $rf 插入 NAT 豁免 + FORWARD 放行"
    else
      sed -i "/^-A POSTROUTING/i -A POSTROUTING -s $LOCAL_NET -d $REMOTE_NET -j RETURN" "$rf"
      sed -i "/^-A FORWARD/i -A FORWARD -s $LOCAL_NET -d $REMOTE_NET -j ACCEPT" "$rf"
      sed -i "/^-A FORWARD/i -A FORWARD -s $REMOTE_NET -d $LOCAL_NET -j ACCEPT" "$rf"
      chmod 640 "$rf"
      ok "已写入 $rf (NAT 豁免 + 双向 FORWARD)"
    fi
    info "镜像模式不跑 iptables 命令, 开机由 netfilter-persistent 恢复"
    return 0
  fi
  local IPT=iptables-legacy
  command -v "$IPT" >/dev/null 2>&1 || IPT=iptables

  if ! $IPT -t nat -L POSTROUTING -n >/dev/null 2>&1; then
    die "nat 表不可用。先确认内核编了 NF_NAT/IPTABLES 且模块已加载"
  fi
  if $IPT -t nat -C POSTROUTING -s "$LOCAL_NET" -d "$REMOTE_NET" -j RETURN 2>/dev/null; then
    ok "nat 豁免规则已存在"
  else
    run $IPT -t nat -I POSTROUTING 1 -s "$LOCAL_NET" -d "$REMOTE_NET" -j RETURN
    ok "已插入: POSTROUTING -s $LOCAL_NET -d $REMOTE_NET -j RETURN"
  fi

  if $IPT -t filter -L FORWARD -n >/dev/null 2>&1; then
    if $IPT -C FORWARD -s "$LOCAL_NET" -d "$REMOTE_NET" -j ACCEPT 2>/dev/null; then
      ok "FORWARD 放行规则已存在"
    else
      run $IPT -I FORWARD 1 -s "$LOCAL_NET" -d "$REMOTE_NET" -j ACCEPT
      run $IPT -I FORWARD 1 -s "$REMOTE_NET" -d "$LOCAL_NET" -j ACCEPT
      ok "已放行 $LOCAL_NET <-> $REMOTE_NET"
    fi
  else
    warn "filter 表不可用(内核没编 IP_NF_FILTER), 跳过 FORWARD 放行。"
    warn "基础 NAT/隧道不受影响; 等编好 iptable_filter.ko 再跑一次本脚本。"
  fi

  if [ -z "$WAN_IF" ]; then
    WAN_IF=$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')
  fi
  info "WAN 口: $WAN_IF"
  if [ "$APPLY_MTU" = "1" ] && [ -n "$WAN_IF" ]; then
    run ip link set dev "$WAN_IF" mtu 1400
    ok "MTU 降到 1400 (ESP 加约 50 字节头, 避免分片)"
  else
    info "MTU 未改。若发现大包不通, 再跑: sudo APPLY_MTU=1 bash install-ipsec.sh"
  fi
}

# ------------------------------------------------------------
# 8) 起服务
# ------------------------------------------------------------
start_service() {
  step "8/8 启动 strongSwan"
  if [ -n "$IMAGE_ROOT" ]; then
    info "镜像模式: 不启服务。板子首启后 systemctl status strongswan 自查"
    local w=$TGT/etc/systemd/system/multi-user.target.wants
    run mkdir -p "$w"
    if [ -f "$TGT/lib/systemd/system/strongswan.service" ] || [ -f "$TGT/usr/lib/systemd/system/strongswan.service" ]; then
      run ln -sf /lib/systemd/system/strongswan.service "$w/strongswan.service"
      ok "已 enable strongswan(软链)"
    else
      warn "镜像里没找到 strongswan.service, 板上要手工 systemctl enable"
    fi
    return 0
  fi
  run systemctl disable --now strongswan-starter >/dev/null 2>&1 || true
  run systemctl enable strongswan >/dev/null 2>&1 || warn "enable 失败"
  run systemctl restart strongswan || die "strongswan 启动失败: journalctl -u strongswan -n 50"
  sleep 2
  run swanctl --load-all || warn "swanctl --load-all 有报错, 看上面输出"
  ok "服务已起"
}

summary() {
  echo
  echo "================ 结果 (MODE=$MODE AUTH=$AUTH) ================"
  if [ -n "$IMAGE_ROOT" ]; then
    echo "  镜像模式落盘清单(相对 $TGT):"
    ls -l "$SWAN_DIR/conf.d" 2>/dev/null | sed 's/^/    /'
    [ -f "$TGT/etc/modules-load.d/ipsec.conf" ] && echo "    etc/modules-load.d/ipsec.conf"
    [ -f "$TGT/etc/sysctl.d/99-gateway-ipsec.conf" ] && echo "    etc/sysctl.d/99-gateway-ipsec.conf"
    [ -f "$TGT/etc/iptables/rules.v4" ] && echo "    etc/iptables/rules.v4"
    echo "  下一步: bash $HERE/../image/preflight.sh --root $TGT --manifest $HERE/../image/manifest.json"
    echo "  之后重打镜像: sudo bash $HERE/../image/bake-rootfs.sh --env bake.env --stages PACK"
    return 0
  fi
  if [ "$DRY_RUN" = "1" ]; then
    echo "  (dry-run 结束, 什么都没改)"
    return 0
  fi
  swanctl --list-conns 2>/dev/null | head -20 || true
  echo
  if swanctl --list-sas 2>/dev/null | grep -q INSTALLED; then
    ok "隧道已建立(有 INSTALLED 的 child SA)"
  else
    case "$MODE" in
      initiator)
        info "隧道尚未建立。正常现象: start_action=trap, 要等有流量触发。"
        info "从 LAN 侧机器 ping 对端内网, 或跑: sudo bash ipsec_status.sh"
        ;;
      responder)
        info "隧道尚未建立。响应方在等对端发起, 不主动探测。"
        info "让对端用 peer-example.conf 那套配置连过来; 本端确认:"
        info "  ss -lunp | grep -E ':500|:4500'    # 两个 UDP 端口在听"
        info "  对端能看到你的公网 IP 且 UDP 500/4500 能进来(路由器要放行)"
        ;;
      both)
        info "隧道尚未建立。双向模式: 本端可发起, 也可等对端发起。"
        info "先看 ss -lunp | grep -E ':500|:4500', 再从任一侧灌流量。"
        ;;
    esac
  fi
  case "$AUTH" in
    psk) info "认证=PSK: 对端 psk.txt 里写同一条密钥(身份用对端自己的 ID)" ;;
    cert) info "认证=证书: 对端要 ca.pem + 自己的证书/私钥; 身份必须落在证书 SAN 里" ;;
    eap-tls)
      info "认证=EAP-TLS: 客户端证书 $LOCAL_CERT, eap_id=$EAP_ID"
      info "对端要信任同一 CA, 并把对端自己的证书配到 remote(可参考 peer-example.conf)"
      ;;
    eap-mschapv2)
      info "认证=EAP-MSCHAPv2: 账号 $EAP_ID, 密码在 $SWAN_DIR/conf.d/gateway-eap-mschapv2-secrets.conf"
      info "失败先看: journalctl -u strongswan -f | grep -i -E 'mschap|eap'"
      ;;
    eap-aka)
      info "认证=EAP-AKA(软 SIM): 密钥在 $SWAN_DIR/conf.d/gateway-eap-aka-secrets.conf(600)"
      info "确认凭据真被 charon 吃到: sudo swanctl --list-creds | grep -A3 $EAP_ID"
      info "看日志: journalctl -u strongswan -f | grep -i -E 'aka|sim|milenage|eap'"
      info "对端必须是 EAP-AKA 服务端(运营商 AAA 或自建带 USIM 库的 strongSwan)"
      ;;
    eap-radius)
      info "认证=EAP: 抓 RADIUS 是否收到请求(后端 radiusd -X); 本端看 charon 日志"
      info "客户端拿到虚拟 IP 后, 还需要 FORWARD/MASQUERADE 才能到 LAN"
      ;;
  esac
  info "体检: sudo bash ipsec_status.sh ; 板端 P0: sudo bash board_p0.sh"
}

if [ -z "$IMAGE_ROOT" ]; then
  need_root
else
  info "镜像模式: 不需要 root, 也跳过 ipsec_status/服务操作"
fi
load_modules || true
install_pkgs
if [ -z "$IMAGE_ROOT" ]; then
  check_auth_env
else
  info "镜像模式跳过凭据体检(证书/软 SIM 在板端首启 provision 后再查)"
fi
render_conf || die "配置未就绪, 停在这里(其余步骤仍可手工继续)"
render_auth_extras || true
write_back_auth || true
apply_sysctl
apply_firewall
start_service
summary
