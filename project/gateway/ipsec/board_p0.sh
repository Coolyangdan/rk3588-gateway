#!/usr/bin/env bash
# ============================================================
# board_p0.sh -- IPsec 落地后的板端 P0 一键体检
# 用法: sudo bash board_p0.sh
# 说明: 只读为主; 唯一会改变系统的动作是 modprobe 加载模块(本来就需要)
# 输出: 每项 [PASS]/[FAIL]/[WARN]/[TODO], 末尾给汇总; 有 FAIL 则 exit 1
#
# 支持四种认证方式(按 conf.d 里的配置自动判断):
#   psk        共用密钥        -> 查 psk.txt 权限/样例值
#   cert       X.509 双向证书  -> 查证书/私钥/CA/有效期/匹配性
#   eap-aka    EAP-AKA 客户端  -> 查插件 + SIM provider + eap_id + K/OPc
#   eap-tls    EAP-TLS 客户端  -> 查插件 + 证书三元组 + CN 与 eap_id
#   eap-mschapv2 MSCHAPv2 客户端 -> 查插件 + 用户名/密码 secrets
#   eap-radius EAP 服务端      -> 查插件 + RADIUS 后端配置/连通性
# ============================================================
set -o pipefail

PASS=0; FAIL=0; WARN=0; TODO=0
ok()   { PASS=$((PASS+1)); printf '  [PASS] %s\n' "$*"; }
bad()  { FAIL=$((FAIL+1)); printf '  [FAIL] %s\n' "$*"; }
warn() { WARN=$((WARN+1)); printf '  [WARN] %s\n' "$*"; }
todo() { TODO=$((TODO+1)); printf '  [TODO] %s\n' "$*"; }
info() { printf '  [--]   %s\n' "$*"; }

# 判配置时先剥掉注释: 模板注释里也写着 remote_addrs = %any / start_action = none,
# 不剥的话"注释写对了、配置写错了"照样 PASS(这是实测踩到的假阳性)。
cfgbody() { sed -e 's/#.*//' "$1"; }

LOCAL_NET=192.168.10.0/24
REMOTE_NET=192.168.20.0/24
PLUG=/usr/lib/ipsec/plugins

KREL=$(uname -r)

echo "============================================================"
echo " 板端 P0 体检   $(date '+%F %T')"
echo "============================================================"

echo "== A. 内核版本与 IPsec 模块 =="
echo "     内核: $KREL"
echo "     已运行: $(uptime -p 2>/dev/null || uptime)"
for m in esp4 ah4 authenc seqiv xcbc iptable_filter; do
  if err=$(modprobe "$m" 2>&1); then
    ok "模块 $m 加载成功"
  else
    bad "模块 $m 加载失败: $err"
  fi
done

MD_BIN=/lib/modules/$KREL/modules.dep.bin
if [ -s "$MD_BIN" ] && grep -aq 'extra/esp4' "$MD_BIN"; then
  ok "modules.dep.bin 非空且收录 extra 模块"
else
  bad "modules.dep.bin 缺失/为空/没收录 extra(modprobe 按名字会失败)"
  info "修复: echo 'search extra updates ubuntu built-in' | sudo tee /etc/depmod.d/gateway.conf; sudo depmod -a; ls -l $MD_BIN"
fi

VER=$(modinfo -F vermagic esp4 2>/dev/null | awk '{print $1}')
if [ -z "$VER" ]; then
  bad "取不到 esp4 的 vermagic(模块没装到 /lib/modules/$KREL ? 先查 modules.dep.bin 是否收录 extra)"
elif [ "$VER" = "$KREL" ]; then
  ok "esp4 vermagic 与运行内核一致: $VER"
else
  bad "esp4 vermagic=$VER 而内核=$KREL  <-- 模块与内核不匹配, 会 invalid module format"
fi

echo "     已加载:"
lsmod | grep -E '^(esp4|ah4|esp6|ah6|authenc|seqiv|xcbc|iptable_filter|xt_esp)( |$)' | awk '{printf "       %-16s %s\n", $1, $3}'

MLD=/etc/modules-load.d/ipsec.conf
if [ -f "$MLD" ]; then
  MISS=""
  for m in esp4 ah4 esp6 ah6 authenc seqiv xcbc xt_esp iptable_filter; do
    grep -qx "$m" "$MLD" || MISS="$MISS $m"
  done
  if [ -z "$MISS" ]; then
    ok "modules-load.d 已配开机自加载(9 项)"
  else
    warn "modules-load.d 缺:$MISS  <-- reboot 后这些模块不会自动加载, 需重跑 install-ipsec.sh"
  fi
else
  warn "没有 $MLD, reboot 后 IPsec 模块不会自动加载(P0-23 会不过)"
fi

echo "== B. XFRM 内核能力 =="
if command -v ip >/dev/null 2>&1; then
  NSTATE=$(ip xfrm state 2>/dev/null | wc -l | tr -d ' ')
  NPOL=$(ip xfrm policy 2>/dev/null | wc -l | tr -d ' ')
  ok "ip xfrm 可用 (state 行数=$NSTATE, policy 行数=$NPOL)"
else
  bad "没有 ip 命令(iproute2 没装)"
fi

echo "== C. strongSwan 服务 =="
if command -v swanctl >/dev/null 2>&1; then
  ok "swanctl 存在: $(swanctl --version 2>/dev/null | head -1)"
else
  bad "swanctl 没装"
fi
if systemctl is-active --quiet strongswan 2>/dev/null; then
  ok "strongswan(charon-systemd) active"
else
  bad "strongswan 不是 active: $(systemctl is-active strongswan 2>/dev/null)"
fi
if systemctl is-active --quiet strongswan-starter 2>/dev/null; then
  bad "legacy strongswan-starter 还在跑, 会和 charon-systemd 抢 socket"
else
  ok "legacy strongswan-starter 已停"
fi

echo "== D. 配置 / 角色 / 认证方式 =="
CONF=/etc/swanctl/conf.d/gateway.conf
CONFR=/etc/swanctl/conf.d/gateway-responder.conf
CONFC=/etc/swanctl/conf.d/gateway-cert.conf
CONFCR=/etc/swanctl/conf.d/gateway-cert-responder.conf
CONFA=/etc/swanctl/conf.d/gateway-eap-aka.conf
CONFE=/etc/swanctl/conf.d/gateway-eap.conf
CONFT=/etc/swanctl/conf.d/gateway-eap-tls.conf
CONFM=/etc/swanctl/conf.d/gateway-eap-mschapv2.conf

HAVE_I=0; HAVE_R=0
[ -f "$CONF" ] && HAVE_I=1
[ -f "$CONFR" ] && HAVE_R=1
if [ "$HAVE_I" = "1" ] && [ "$HAVE_R" = "1" ]; then
  MODE=both
elif [ "$HAVE_I" = "1" ]; then
  MODE=initiator
elif [ "$HAVE_R" = "1" ]; then
  MODE=responder
elif [ -f "$CONFC" ] || [ -f "$CONFCR" ]; then
  if [ -f "$CONFC" ] && [ -f "$CONFCR" ]; then MODE=both
  elif [ -f "$CONFC" ]; then MODE=initiator
  else MODE=responder; fi
elif [ -f "$CONFA" ] || [ -f "$CONFE" ]; then
  if [ -f "$CONFA" ]; then MODE=initiator; else MODE=responder; fi
elif [ -f "$CONFT" ] || [ -f "$CONFM" ]; then
  MODE=initiator
else
  MODE=none
fi
echo "     检测到的角色: MODE=$MODE"
if [ "$MODE" = "none" ]; then
  todo "conf.d 下没有 gateway*.conf: 首启未跑 install-ipsec, 隧道未配置(模板见 /opt/gateway/ipsec/)"
fi

AUTH_LIST=""
[ -f "$CONFA" ] && AUTH_LIST="$AUTH_LIST eap-aka"
[ -f "$CONFE" ] && AUTH_LIST="$AUTH_LIST eap-radius"
[ -f "$CONFT" ] && AUTH_LIST="$AUTH_LIST eap-tls"
[ -f "$CONFM" ] && AUTH_LIST="$AUTH_LIST eap-mschapv2"
{ [ -f "$CONFC" ] || [ -f "$CONFCR" ]; } && AUTH_LIST="$AUTH_LIST cert"
{ [ "$HAVE_I" = "1" ] || [ "$HAVE_R" = "1" ]; } && AUTH_LIST="$AUTH_LIST psk"
AUTH=$(printf '%s\n' "$AUTH_LIST" | awk '{print $1}')
if [ -z "$AUTH" ]; then AUTH=none; fi
echo "     检测到的认证: AUTH=$AUTH"
NAUTH=$(printf '%s\n' "$AUTH_LIST" | wc -w | tr -d ' ')
if [ "$NAUTH" -gt 1 ]; then
  bad "conf.d 里同时存在多种认证配置($AUTH_LIST), 换认证时旧文件没清干净 -> 会同时加载"
else
  ok "只有一种认证配置($AUTH)"
fi

# check_conf <文件> <是否响应方 1/0> <remote_ts 允许动态 1/0>
check_conf() {
  local f="$1" is_resp="$2" dyn="$3" base nts
  base=$(basename "$f")
  if grep -qE '@[A-Z_]+@' "$f"; then
    bad "$base 里还有没替换的占位符: $(grep -oE '@[A-Z_]+@' "$f" | sort -u | tr '\n' ' ')"
  else
    ok "$base 占位符已全部替换"
  fi
  cfgbody "$f" | grep -q 'local_ts'  && ok "$base 有 local_ts"  || bad "$base 缺 local_ts"
  if [ "$dyn" = "1" ]; then
    nts=$(cfgbody "$f" | grep -c 'remote_ts' || true)
    if [ "$nts" = "0" ]; then
      ok "$base 没有 remote_ts(远程接入, 由客户端协商)"
    else
      ok "$base 有 remote_ts"
    fi
  else
    cfgbody "$f" | grep -q 'remote_ts' && ok "$base 有 remote_ts" || bad "$base 缺 remote_ts"
  fi
  # 地址池必须落在 remote_ts 内(缺陷: 池与 TS 不相交 → 客户端拿到虚拟 IP 后单向不通)
  local pool_net ts_body
  pool_net=$(cfgbody "$f" | sed -n 's/.*addrs[[:space:]]*=[[:space:]]*\([0-9.]*\)\.2-.*/\1.0\/24/p; s/.*addrs[[:space:]]*=[[:space:]]*\([0-9.]*\/[0-9]*\).*/\1/p' | head -1)
  ts_body=$(cfgbody "$f" | grep -m1 'remote_ts' || true)
  if [ -n "$pool_net" ] && [ -n "$ts_body" ]; then
    case "$ts_body" in
      *"$pool_net"*) ok "$base: 地址池网段 $pool_net 在 remote_ts 内";;
      *) bad "$base: 地址池 $pool_net 不在 remote_ts 内($ts_body), 客户端会单向不通";;
    esac
  fi
  if [ "$is_resp" = "1" ]; then
    if cfgbody "$f" | grep -qE 'remote_addrs[[:space:]]*=[[:space:]]*%any'; then
      ok "$base: remote_addrs=%any (接受对端连入)"
    else
      bad "$base: remote_addrs 不是 %any, 对端换了 IP 就连不进来"
    fi
    if cfgbody "$f" | grep -qE 'start_action[[:space:]]*=[[:space:]]*none'; then
      ok "$base: start_action=none (服务端不主动发起)"
    else
      bad "$base: start_action 不是 none"
    fi
    if cfgbody "$f" | grep -qE 'unique[[:space:]]*=[[:space:]]*replace'; then
      ok "$base: unique=replace (对端重连替换旧 SA)"
    else
      bad "$base: 缺 unique=replace, 对端重连会堆积 SA"
    fi
  fi
}

case "$AUTH" in
  psk)
    case "$MODE" in
      initiator) check_conf "$CONF" 0 0 ;;
      responder) check_conf "$CONFR" 1 0 ;;
      both)      check_conf "$CONF" 0 0; check_conf "$CONFR" 1 0 ;;
      none)      bad "conf.d 下没有任何 gateway*.conf" ;;
    esac
    ;;
  cert)
    case "$MODE" in
      initiator) check_conf "$CONFC" 0 0 ;;
      responder) check_conf "$CONFCR" 1 0 ;;
      both)      check_conf "$CONFC" 0 0; check_conf "$CONFCR" 1 0 ;;
      *)         bad "cert 认证下没有可用的证书 connection" ;;
    esac
    ;;
  eap-aka)
    check_conf "$CONFA" 0 0
    if cfgbody "$CONFA" | grep -qE 'eap_id[[:space:]]*=[[:space:]]*[^ ]'; then
      ok "gateway-eap-aka.conf 里有 eap_id"
    else
      bad "gateway-eap-aka.conf 缺 eap_id(IMSI), 认证会被拒"
    fi
    cfgbody "$CONFA" | grep -qE 'auth[[:space:]]*=[[:space:]]*eap-aka' \
      && ok "local.auth=eap-aka" || bad "local.auth 不是 eap-aka"
    ;;
  eap-tls)
    check_conf "$CONFT" 0 0
    cfgbody "$CONFT" | grep -qE 'auth[[:space:]]*=[[:space:]]*eap-tls' \
      && ok "local.auth=eap-tls" || bad "local.auth 不是 eap-tls"
    cfgbody "$CONFT" | grep -qE 'eap_id[[:space:]]*=[[:space:]]*[^ ]' \
      && ok "gateway-eap-tls.conf 里有 eap_id" || bad "gateway-eap-tls.conf 缺 eap_id"
    cfgbody "$CONFT" | grep -qE 'certs[[:space:]]*=' \
      && ok "connection 里指定了客户端证书" || bad "connection 缺 certs="
    ;;
  eap-mschapv2)
    check_conf "$CONFM" 0 0
    cfgbody "$CONFM" | grep -qE 'auth[[:space:]]*=[[:space:]]*eap-mschapv2' \
      && ok "local.auth=eap-mschapv2" || bad "local.auth 不是 eap-mschapv2"
    cfgbody "$CONFM" | grep -qE 'eap_id[[:space:]]*=[[:space:]]*[^ ]' \
      && ok "gateway-eap-mschapv2.conf 里有 eap_id" || bad "gateway-eap-mschapv2.conf 缺 eap_id"
    ;;
  eap-radius)
    check_conf "$CONFE" 1 1
    cfgbody "$CONFE" | grep -qE 'auth[[:space:]]*=[[:space:]]*eap-radius' \
      && ok "remote.auth=eap-radius(转给 RADIUS)" || bad "remote.auth 不是 eap-radius"
    cfgbody "$CONFE" | grep -qE 'auth[[:space:]]*=[[:space:]]*pubkey' \
      && ok "local.auth=pubkey(服务器证书)" || bad "local.auth 不是 pubkey"
    ;;
  none)
    todo "认不出认证方式: conf.d 下没有 gateway*.conf(首启未跑 install-ipsec)"
    ;;
esac

if [ "$AUTH" = "psk" ]; then
  PSK=/etc/swanctl/psk.txt
  if [ -f "$PSK" ]; then
    PERM=$(stat -c '%a %U:%G' "$PSK" 2>/dev/null)
    if [ "$PERM" = "600 root:root" ]; then
      ok "psk.txt 权限正确: $PERM"
    else
      bad "psk.txt 权限是 $PERM, 应为 600 root:root"
    fi
    grep -q 'CHANGE_ME' "$PSK" && bad "psk.txt 还是样例值 CHANGE_ME" || ok "psk.txt 已填真实密钥"
  else
    bad "缺 $PSK"
  fi
else
  info "AUTH=$AUTH, 不检查 psk.txt"
fi

echo "== D2. UDP 500/4500 监听(响应方/双向模式必需) =="
case "$MODE" in
  responder|both)
    if swanctl --list-conns 2>/dev/null | grep -qE 'gateway-responder|gateway-cert-responder|gateway-eap'; then
      ok "swanctl 已加载服务端 connection"
    else
      bad "swanctl 里没有服务端 connection: sudo swanctl --load-all"
    fi
    if command -v ss >/dev/null 2>&1; then
      # ss -lun 的列: State Recv-Q Send-Q Local-Address:Port Peer-Address:Port -> 本地是第 4 列;
      # 表头行第 4 列是 Local-Address:Port, 不会被下面的 :500/:4500 过滤命中, 故不必依赖行号。
      LPORTS=$(ss -lun 2>/dev/null | awk '{print $4}' | grep -oE ':(500|4500)$' | sort -u | tr '\n' ' ')
      echo "     在听的 UDP 端口: $LPORTS"
      case "$LPORTS" in
        *:500*)  ok "UDP 500 在听 (IKE)" ;;
        *)       bad "UDP 500 没在听, 对端连不进来: systemctl restart strongswan; journalctl -u strongswan -n 30" ;;
      esac
      case "$LPORTS" in
        *:4500*) ok "UDP 4500 在听 (NAT-T)" ;;
        *)       warn "UDP 4500 没在听: 对端在 NAT 后面时协商不了 NAT-T" ;;
      esac
    else
      warn "没有 ss 命令, 跳过端口监听检查"
    fi
    todo "外部可达性只能人工确认: 对端能否把 UDP 500/4500 发到本机公网 IP(路由器端口映射/CGNAT)"
    ;;
  initiator)
    warn "当前是发起方模式(MODE=initiator), 不需要外部连入; 想双向监听请用 MODE=both 重装"
    ;;
esac

echo "== E. 转发 / rp_filter / 防火墙 =="
IPF=$(cat /proc/sys/net/ipv4/ip_forward 2>/dev/null)
if [ "$IPF" = "1" ]; then ok "ip_forward=1"; else bad "ip_forward=$IPF, 应为 1"; fi
for f in all default; do
  RP=$(cat /proc/sys/net/ipv4/conf/$f/rp_filter 2>/dev/null)
  if [ "$RP" = "2" ]; then
    ok "rp_filter/$f=2 (宽松, IPsec 必需)"
  else
    bad "rp_filter/$f=$RP, IPsec 场景需要 2"
  fi
done
if command -v iptables-legacy >/dev/null 2>&1; then
  if iptables-legacy -t nat -C POSTROUTING -s "$LOCAL_NET" -d "$REMOTE_NET" -j RETURN 2>/dev/null; then
    ok "nat 豁免规则在(内网互访不做 MASQUERADE)"
  else
    bad "缺 nat 豁免规则: iptables-legacy -t nat -I POSTROUTING 1 -s $LOCAL_NET -d $REMOTE_NET -j RETURN"
  fi
  if iptables-legacy -t filter -L FORWARD -n >/dev/null 2>&1; then
    ok "filter 表可用, FORWARD 放行规则能下发"
  else
    warn "filter 表不可用(CONFIG_IP_NF_FILTER 没编), 只能靠默认 ACCEPT 放行"
  fi
else
  bad "没有 iptables-legacy"
fi

echo "== F. 隧道状态(需要先配对端) =="
SAS=$(swanctl --list-sas 2>/dev/null)
if printf '%s' "$SAS" | grep -q 'INSTALLED'; then
  ok "存在 INSTALLED 的 CHILD_SA"
  printf '%s\n' "$SAS" | sed 's/^/       /' | head -14
else
  if [ "$MODE" = "responder" ]; then
    todo "还没有 INSTALLED 的 CHILD_SA; 响应方在等对端发起, 不要 swanctl --initiate"
  else
    todo "还没有 INSTALLED 的 CHILD_SA; 起隧道: swanctl --initiate --child net-net"
  fi
  if printf '%s' "$SAS" | grep -qE 'CONNECTING|ESTABLISHED'; then
    printf '%s\n' "$SAS" | sed 's/^/       /' | head -10
  fi
fi

echo "== G. 网关三服务(阶段1 回归) =="
for s in gateway-control gateway-uplink gateway-detect; do
  if systemctl is-active --quiet "$s" 2>/dev/null; then
    ok "$s active"
  else
    bad "$s 不是 active: $(systemctl is-active "$s" 2>/dev/null)"
  fi
done

echo "== H. 遥测里的 vpn 字段 =="
if command -v mosquitto_sub >/dev/null 2>&1; then
  OUT=$(timeout 10 mosquitto_sub -h 127.0.0.1 -t 'gateway/rk3588/telemetry' -C 1 2>/dev/null)
  if [ -n "$OUT" ]; then
    printf '       样例: %s\n' "$(printf '%s' "$OUT" | head -c 300)"
    case "$OUT" in
      *'"vpn"'*) ok "遥测里带 vpn 字段";;
      *) todo "遥测里暂无 vpn 字段(隧道没起来时 vpn 段可能被省略)";;
    esac
    case "$OUT" in
      *'"auth"'*) ok "vpn 段里带 auth 字段(能看出当前用哪种认证)";;
      *) warn "vpn 段里没有 auth 字段(旧版 control_service?)";;
    esac
  else
    todo "10 秒内没收到遥测(检查 mosquitto 与 gateway-control)"
  fi
else
  warn "没有 mosquitto_sub, 跳过遥测检查"
fi

echo "== I. 认证方式体检 (AUTH=$AUTH) =="
case "$AUTH" in
  psk)
    ok "PSK: 权限与样例值已在上面的 D 段检查"
    todo "PSK 强度只能人工判断: 建议 openssl rand -base64 32 生成, 不要用单词/日期"
    ;;
  cert)
    LC=/etc/swanctl/x509/gateway.pem
    LK=/etc/swanctl/private/gateway.key
    CA=/etc/swanctl/x509ca/ca.pem
    for f in "$LC" "$LK" "$CA"; do
      if [ -s "$f" ]; then ok "存在 $f"; else bad "缺 $f(跑 sudo bash gen-certs.sh 或手工放)"; fi
    done
    if [ -s "$LK" ]; then
      PM=$(stat -c '%a' "$LK" 2>/dev/null)
      if [ "$PM" = "600" ]; then ok "私钥权限 600"; else bad "私钥权限 $PM, 应为 600: chmod 600 $LK"; fi
    fi
    if command -v openssl >/dev/null 2>&1 && [ -s "$LC" ]; then
      if openssl x509 -in "$LC" -noout -checkend 2592000 >/dev/null 2>&1; then
        ok "服务器证书 30 天内不过期"
      else
        warn "服务器证书已过期或 30 天内过期: openssl x509 -in $LC -noout -dates"
      fi
      SUBJ=$(openssl x509 -in "$LC" -noout -subject 2>/dev/null | sed 's/^subject=//')
      echo "       证书主体: $SUBJ"
      if [ -s "$LK" ]; then
        CM=$(openssl x509 -noout -modulus -in "$LC" 2>/dev/null | openssl sha256 2>/dev/null)
        KM=$(openssl rsa -noout -modulus -in "$LK" 2>/dev/null | openssl sha256 2>/dev/null)
        if [ -n "$CM" ] && [ "$CM" = "$KM" ]; then
          ok "证书与私钥匹配"
        else
          warn "证书/私钥匹配性未确认(EC 密钥正常); 连不上先查这个"
        fi
      fi
    else
      warn "没有 openssl 或证书缺失, 跳过有效期/匹配检查"
    fi
    ;;
  eap-aka)
    if [ -f "$PLUG/libstrongswan-eap-aka.so" ]; then
      ok "eap-aka 插件在"
    else
      bad "缺 eap-aka 插件: apt-get install -y libcharon-extra-plugins"
    fi
    PROV=0
    [ -f "$PLUG/libstrongswan-eap-sim-pcsc.so" ] && PROV=1
    ls "$PLUG"/libstrongswan-*3gpp*.so >/dev/null 2>&1 && PROV=1
    if [ "$PROV" = "1" ]; then
      ok "SIM provider 在"
    else
      bad "没有任何 SIM provider(eap-sim-pcsc / eap-aka-3gpp): 只有骨架跑不了 AKA, 必须源码编译"
    fi
    if cfgbody "$CONFA" | grep -qE 'eap_id[[:space:]]*=[[:space:]]*[^ ]'; then
      ok "配置里有 eap_id"
    else
      bad "配置里没 eap_id"
    fi
    SS=/etc/swanctl/sim
    if [ -d "$SS" ]; then
      PM=$(stat -c '%a' "$SS" 2>/dev/null)
      if [ "$PM" = "700" ]; then ok "软 SIM 目录权限 700: $SS"; else bad "软 SIM 目录权限 $PM, 应为 700"; fi
      BADF=$(find "$SS" -type f ! -perm 600 2>/dev/null | head -5)
      if [ -z "$BADF" ]; then ok "软 SIM 文件权限都是 600"; else bad "这些文件不是 600: $BADF"; fi
      todo "软 SIM 的 K/OPc 是核心机密: 别进 git, 别截图, 出厂设备要唯一"
    fi
    ;;
  eap-tls)
    if [ -f "$PLUG/libstrongswan-eap-tls.so" ]; then
      ok "eap-tls 插件在"
    else
      bad "缺 eap-tls 插件: apt-get install -y libcharon-extra-plugins"
    fi
    for f in /etc/swanctl/x509/gateway.pem /etc/swanctl/private/gateway.key /etc/swanctl/x509ca/ca.pem; do
      if [ -s "$f" ]; then ok "存在 $f"; else bad "缺 $f(跑 sudo bash gen-certs.sh)"; fi
    done
    if [ -s /etc/swanctl/private/gateway.key ]; then
      PM=$(stat -c '%a' /etc/swanctl/private/gateway.key 2>/dev/null)
      if [ "$PM" = "600" ]; then ok "私钥权限 600"; else bad "私钥权限 $PM, 应为 600"; fi
    fi
    EID=$(cfgbody "$CONFT" | awk -F= '/eap_id[[:space:]]*=/{gsub(/[[:space:]]/,"",$2);print $2;exit}')
    echo "       eap_id(期望的身份): $EID"
    if command -v openssl >/dev/null 2>&1 && [ -s /etc/swanctl/x509/gateway.pem ]; then
      CN=$(openssl x509 -in /etc/swanctl/x509/gateway.pem -noout -subject 2>/dev/null | sed -n 's/.*CN[[:space:]]*=[[:space:]]*\([^,\/]*\).*/\1/p')
      if [ -n "$EID" ] && [ "$CN" = "$EID" ]; then
        ok "证书 CN 与 eap_id 一致: $EID"
      else
        warn "证书 CN=$CN 与 eap_id=$EID 不一致(有的服务端按 CN 校验 EAP 身份)"
      fi
      if openssl x509 -in /etc/swanctl/x509/gateway.pem -noout -checkend 2592000 >/dev/null 2>&1; then
        ok "客户端证书 30 天内不过期"
      else
        warn "客户端证书已过期或 30 天内过期"
      fi
    else
      warn "没有 openssl 或证书缺失, 跳过 CN/有效期检查"
    fi
    ;;
  eap-mschapv2)
    if [ -f "$PLUG/libstrongswan-eap-mschapv2.so" ]; then
      ok "eap-mschapv2 插件在"
    else
      bad "缺 eap-mschapv2 插件(发行版包未必带): sudo bash build-aka-provider.sh"
    fi
    if cfgbody "$CONFM" | grep -qE 'eap_id[[:space:]]*=[[:space:]]*[^ ]'; then
      ok "配置里有 eap_id(用户名)"
    else
      bad "配置里没 eap_id"
    fi
    if [ -s /etc/swanctl/x509ca/ca.pem ]; then
      ok "服务端 CA 证书在(用来验对端)"
    else
      bad "缺 /etc/swanctl/x509ca/ca.pem"
    fi
    ;;
  eap-radius)
    if [ -f "$PLUG/libstrongswan-eap-radius.so" ]; then
      ok "eap-radius 插件在"
    else
      bad "缺 eap-radius 插件: apt-get install -y libcharon-extra-plugins"
    fi
    RC=/etc/strongswan.d/charon/99-gateway-auth.conf
    if [ -s "$RC" ]; then
      ok "RADIUS 后端配置存在: $RC"
      RPM=$(stat -c '%a' "$RC" 2>/dev/null)
      if [ "$RPM" = "600" ]; then ok "配置权限 600(里面有共享密钥)"; else bad "配置权限 $RPM, 应为 600"; fi
      RSRV=$(cfgbody "$RC" | awk -F= '/address[[:space:]]*=/{gsub(/[[:space:]]/,"",$2);print $2;exit}')
      RPRT=$(cfgbody "$RC" | awk -F= '/auth_port[[:space:]]*=/{gsub(/[[:space:]]/,"",$2);print $2;exit}')
      RADDR="$RSRV"
      if [ -z "$RADDR" ]; then RADDR="?"; fi
      RPORT="$RPRT"
      if [ -z "$RPORT" ]; then RPORT="1812"; fi
      echo "       RADIUS 后端: $RADDR:$RPORT"
      if command -v nc >/dev/null 2>&1 && [ -n "$RSRV" ]; then
        if nc -zu -w 3 "$RSRV" "$RPORT" 2>/dev/null; then
          ok "RADIUS UDP $RPORT 可达"
        else
          warn "RADIUS UDP $RPORT 探测失败(nc -zu 对无响应服务常误报, 以后端日志为准)"
        fi
      else
        warn "没有 nc 或没配 address, 跳过 RADIUS 连通性探测"
      fi
    else
      bad "缺 $RC: AUTH=eap-radius 的后端配置没落盘"
    fi
    todo "后端方法验证要人工: EAP-TLS/TTLS/PEAP/EAP-SIM 可用; EAP-AKA 上游 FreeRADIUS 3 无 rlm_eap_aka"
    ;;
  none)
    bad "认不出认证方式, 跳过认证体检"
    ;;
esac

echo "== K. 凭据(secrets)与插件开关 =="
CH=/etc/strongswan.d/charon/99-gateway-auth.conf
SAKA=/etc/swanctl/conf.d/gateway-eap-aka-secrets.conf
SMSCH=/etc/swanctl/conf.d/gateway-eap-mschapv2-secrets.conf
case "$AUTH" in
  eap-aka)
    if [ -s "$SAKA" ]; then
      ok "软 SIM 凭据存在: $SAKA"
      PM=$(stat -c '%a' "$SAKA" 2>/dev/null)
      if [ "$PM" = "600" ]; then ok "凭据权限 600"; else bad "凭据权限 $PM, 应为 600(里面是 K/OPc)"; fi
      KH=$(cfgbody "$SAKA" | sed -n 's/.*secret[[:space:]]*=[[:space:]]*0x\([0-9a-fA-F]*\).*/\1/p' | head -1)
      KLEN=$(printf '%s' "$KH" | wc -c | tr -d ' ')
      case "$KLEN" in
        32) ok "secret 是 32 位 hex(只给 K, 约定 OPc 全 0)";;
        64) ok "secret 是 64 位 hex(K+OPc, 常规)";;
        0)  bad "凭据里没有 secret = 0x..., eap-aka-3gpp 读不到密钥";;
        *)  bad "secret 长度 $KLEN 位 hex, 只接受 32 或 64";;
      esac
      if [ -n "$KH" ]; then
        Z=$(printf '%s' "$KH" | tr -d '0')
        if [ -z "$Z" ]; then bad "K/OPc 全是 0: 占位没填, 认证必失败"; fi
      fi
      SID=$(cfgbody "$SAKA" | sed -n 's/^[[:space:]]*eap-\([0-9A-Za-z_@.-]*\)[[:space:]]*{.*/\1/p' | head -1)
      EID=$(cfgbody "$CONFA" | awk -F= '/eap_id[[:space:]]*=/{gsub(/[[:space:]]/,"",$2);print $2;exit}')
      if [ -z "$SID" ]; then SID="?"; fi
      if [ -z "$EID" ]; then EID="?"; fi
      if [ "$SID" = "$EID" ]; then
        ok "secrets 的 id 与 eap_id 一致: $EID"
      else
        bad "secrets 的 id=$SID 与配置的 eap_id=$EID 不一致(必须逐字相同)"
      fi
    else
      bad "缺 $SAKA: AUTH=eap-aka 没有 K+OPc 跑不了"
    fi
    P3=$(ls "$PLUG"/libstrongswan-*3gpp*.so 2>/dev/null | head -1)
    if [ -n "$P3" ]; then
      ok "3GPP 软 SIM provider: $P3"
    else
      todo "没有 eap-aka-3gpp.so(读真卡用 pcsc, 软 SIM 先编): sudo bash build-aka-provider.sh"
    fi
    if [ -s "$CH" ] && cfgbody "$CH" | grep -q 'eap-aka'; then
      ok "charon 已打开 eap-aka 插件"
    else
      bad "缺 $CH 或没开 eap-aka"
    fi
    if [ -n "$P3" ]; then
      if cfgbody "$CH" | grep -q 'eap-aka-3gpp'; then
        ok "charon 已打开 eap-aka-3gpp 插件"
      else
        bad "插件文件在但 charon 没开: swanctl --list-plugins 里看不到它"
      fi
    fi
    CHK=/opt/gateway/tools/aka_secrets_check.py
    if [ -f "$CHK" ] && command -v python3 >/dev/null 2>&1; then
      if python3 "$CHK" --check --dir /etc/swanctl >/tmp/aka_check.out 2>&1; then
        ok "aka_secrets_check.py 复核通过"
      else
        bad "aka_secrets_check.py 报问题: cat /tmp/aka_check.out"
      fi
    else
      info "没有 $CHK, 跳过 python 复核(可 copy tools/aka_secrets_check.py 过去)"
    fi
    todo "K/OPc 数值本身对不对只能看对端结果: journalctl -u strongswan | grep -i -E 'aka|sim|eap'"
    ;;
  eap-mschapv2)
    if [ -s "$SMSCH" ]; then
      ok "用户名/密码凭据存在: $SMSCH"
      PM=$(stat -c '%a' "$SMSCH" 2>/dev/null)
      if [ "$PM" = "600" ]; then ok "凭据权限 600"; else bad "凭据权限 $PM, 应为 600"; fi
      if cfgbody "$SMSCH" | grep -qE 'secret[[:space:]]*='; then ok "有 secret 行"; else bad "凭据里没有 secret"; fi
    else
      bad "缺 $SMSCH: AUTH=eap-mschapv2 没有密码跑不了"
    fi
    if [ -s "$CH" ] && cfgbody "$CH" | grep -q 'eap-mschapv2'; then
      ok "charon 已打开 eap-mschapv2 插件"
    else
      bad "缺 $CH 或没开 eap-mschapv2"
    fi
    todo "密码对不对靠对端: 失败看 journalctl -u strongswan | grep -i mschap"
    ;;
  eap-tls)
    ok "EAP-TLS 用证书做凭据, 证书检查在 I 段"
    todo "对端要信任同一个 CA; 客户端证书续期后记得 swanctl --load-creds"
    ;;
  cert)
    ok "证书模式凭据 = x509 文件, D/I 段已覆盖"
    ;;
  psk)
    info "PSK 模式没有 secrets 文件, 跳过"
    ;;
  *)
    info "AUTH=$AUTH, 跳过凭据检查"
    ;;
esac

echo "== M. 镜像与出厂身份(根文件系统固化是否生效) =="
REL=/etc/gateway/image-release
if [ -f "$REL" ]; then
  ok "image-release 在位"
  for k in image_version image_built_at gateway_version ipsec_version kernel_release distro; do
    if grep -q "^$k=" "$REL"; then :; else bad "image-release 缺键 $k"; fi
  done
  IV=$(sed -n 's/^image_version=//p' "$REL")
  IK=$(sed -n 's/^kernel_release=//p' "$REL")
  ok "镜像版本 $IV (打镜像时的内核 $IK)"
  if [ "$IK" = "$KREL" ]; then
    ok "运行内核与镜像记录一致: $KREL"
  else
    bad "运行内核 $KREL != 镜像记录 $IK(烧的不是这套镜像, 或内核被替换过)"
  fi
else
  bad "缺 /etc/gateway/image-release —— 这台跑的不是 bake-rootfs.sh 打出来的镜像"
  info "临时可用: 按资料里的手工步骤装, 但出厂前一定要走镜像固化"
fi

GW=/opt/gateway
for f in control_service.py uplink_service.py detect_service.py common.py detector.py; do
  if [ -f "$GW/$f" ]; then :; else bad "缺 $GW/$f"; fi
done
[ -f "$GW/common.py" ] && ok "网关程序在位($(ls "$GW"/*.py 2>/dev/null | wc -l) 个 .py)"
if [ -d "$GW/vendor" ]; then
  NVD=$(ls "$GW/vendor" 2>/dev/null | wc -l)
  ok "vendor 依赖目录在位($NVD 项)"
  for v in pymodbus paho; do
    if ls -d "$GW/vendor/$v"* >/dev/null 2>&1; then ok "vendor/$v"; else bad "vendor 缺 $v(pip 依赖没解包)"; fi
  done
else
  warn "没有 $GW/vendor —— 依赖可能靠 pip 现装, 断网现场会崩"
fi
NM=$(ls "$GW/models"/*.rknn 2>/dev/null | wc -l)
if [ "$NM" -ge 1 ]; then ok "模型 $NM 个在 $GW/models"; else bad "模型目录没有 .rknn"; fi

if [ -f /var/lib/gateway/device.json ]; then
  ok "device.json 已生成(首启 provision 跑过)"
  DP=$(stat -c '%a' /var/lib/gateway/device.json 2>/dev/null)
  if [ "$DP" = "600" ]; then ok "device.json 权限 600"; else warn "device.json 权限 $DP, 建议 600"; fi
  if grep -q 'device_id' /var/lib/gateway/device.json && grep -q 'api_token' /var/lib/gateway/device.json; then
    ok "device.json 含 device_id 与 api_token"
  else
    bad "device.json 不完整(缺 device_id/api_token)"
  fi
else
  bad "缺 /var/lib/gateway/device.json —— 首启配给没跑(systemctl status gateway-provision)"
fi
for d in inbox processed out; do
  if [ -d "/var/lib/gateway/$d" ]; then :; else warn "缺 /var/lib/gateway/$d"; fi
done
[ -f /etc/gateway/config.yaml ] && ok "config.yaml 在位"
if [ -f /etc/gateway/config.yaml ] && grep -q '^image:' /etc/gateway/config.yaml; then
  ok "config.yaml 有 image 段(telemetry 会带镜像身份)"
else
  warn "config.yaml 没有 image 段(升级镜像后 telemetry 少了 image 字段)"
fi

for u in gateway-control gateway-uplink gateway-detect gateway-provision gateway-netcfg; do
  if systemctl is-enabled "$u.service" >/dev/null 2>&1; then :; else bad "$u 未 enable(重启不会自启)"; fi
done
ok "五个 gateway unit 已 enable"
for u in gateway-control gateway-uplink gateway-detect; do
  if systemctl is-active "$u.service" >/dev/null 2>&1; then ok "$u 运行中"; else bad "$u 没跑: journalctl -u $u -n 30"; fi
done

if [ -f /etc/iptables/rules.v4 ]; then
  ok "iptables 规则文件在位"
  if grep -q 'MASQUERADE' /etc/iptables/rules.v4; then ok "rules.v4 含 MASQUERADE"; else bad "rules.v4 没有 MASQUERADE(下游上不了网)"; fi
  if iptables-legacy -t nat -S POSTROUTING 2>/dev/null | grep -q MASQUERADE; then
    ok "运行中的 nat 表里有 MASQUERADE"
  else
    bad "运行中的 nat 表没有 MASQUERADE(规则没被套用: systemctl restart netfilter-persistent)"
  fi
else
  warn "缺 /etc/iptables/rules.v4(重启后防火墙规则会丢)"
fi

if [ -f /etc/systemd/network/10-lan.network ] && [ -f /etc/systemd/network/20-wan-wifi.network ]; then
  ok "systemd-networkd 的 LAN/WAN 配置在位"
else
  warn "缺 /etc/systemd/network 下的 LAN/WAN 配置"
fi
# LAN 地址从 netcfg.conf 读, 不在脚本里写死(镜像默认 192.168.10.48, 不再用 .1)
lan_cidr=$(sed -n 's/^LAN_CIDR=//p' /etc/gateway/netcfg.conf 2>/dev/null | head -1)
[ -n "$lan_cidr" ] || lan_cidr=192.168.10.48/24
lan_ip=${lan_cidr%/*}
if ip -4 addr show 2>/dev/null | grep -q "inet $lan_ip/"; then
  ok "LAN 地址 $lan_ip 已生效($lan_cidr)"
else
  warn "没看到 $lan_ip(检查 netcfg.sh 与网口名; 镜像默认 192.168.10.48)"
fi

if [ -e /usr/bin/qemu-aarch64-static ]; then
  bad "镜像里残留 qemu-aarch64-static(bake P9 没清干净)"
else
  ok "无 qemu-aarch64-static 残留"
fi
if [ -e /usr/sbin/policy-rc.d ]; then
  bad "镜像里残留 policy-rc.d(板上装包不会起服务)"
else
  ok "无 policy-rc.d 残留"
fi
if [ -e /.bake-backup ]; then
  bad "根目录残留 /.bake-backup(bake P9 没清干净)"
else
  ok "无 /.bake-backup 残留"
fi
if [ -e /etc/systemd/system/multi-user.target.wants/strongswan-starter.service ]; then
  bad "strongswan-starter 仍自启, 会与 charon 争 IKE 端口"
else
  ok "strongswan-starter 未自启"
fi

echo "============================================================"
printf ' 汇总: PASS=%d  FAIL=%d  WARN=%d  TODO=%d\n' "$PASS" "$FAIL" "$WARN" "$TODO"
if [ "$FAIL" -gt 0 ]; then
  echo " 结论: 有 FAIL, 按上面提示逐项修; 修完再跑一次本脚本。"
  echo "============================================================"
  exit 1
fi
if [ "$TODO" -gt 0 ]; then
  echo " 结论: 静态项全过; TODO 项需要配对端/起隧道/跑满一个上报周期后复测。"
else
  echo " 结论: 全部通过。"
fi
echo "============================================================"
exit 0
