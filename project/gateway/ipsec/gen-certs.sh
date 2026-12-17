#!/usr/bin/env bash
# ============================================================
# gen-certs.sh —— 生成 IPsec 用的 CA / 服务器证书 / 客户端证书
#
# 用途: 把认证方式从"共用一串 PSK"换成"每端一张证书 + 一把私钥"。
# 自签 CA 适合工厂内网; 有企业 PKI 的话直接拿现成证书, 不用跑本脚本。
#
# 用法(板上):
#   sudo bash gen-certs.sh                 # 生成并装到 /etc/swanctl
#   sudo FORCE=1 bash gen-certs.sh         # 覆盖已有
#   sudo CERT_DIR=/root/certs bash gen-certs.sh   # 只生成不安装
#
# 产物:
#   ca.pem             CA 证书(两端都要有)
#   gateway.pem/.key   板子自己的证书/私钥
#   peer.pem/.key      对端的证书/私钥(拷给对方)
# ============================================================
set -o pipefail

CERT_DIR="${CERT_DIR:-/etc/swanctl}"
OUT="${OUT:-$CERT_DIR}"
DAYS="${DAYS:-3650}"
CA_CN="${CA_CN:-ATK-Gateway-CA}"
SRV_CN="${SRV_CN:-gateway@atk}"
SRV_DNS="${SRV_DNS:-gateway.atk}"
CLI_CN="${CLI_CN:-peer@plant}"
CLI_DNS="${CLI_DNS:-peer.plant}"
FORCE="${FORCE:-0}"

ok()   { echo "  [OK]   $*"; }
info() { echo "  [--]   $*"; }
die()  { echo "  [FAIL] $*" >&2; exit 1; }

command -v openssl >/dev/null 2>&1 || die "没装 openssl: apt-get install -y openssl"
[ "$(id -u)" = "0" ] || [ "$OUT" != "/etc/swanctl" ] || die "装到 /etc/swanctl 需要 root: sudo bash gen-certs.sh"

mkdir -p "$OUT" || die "建不了目录 $OUT"
TMP=$(mktemp -d) || die "mktemp 失败"
chmod 700 "$TMP"

# 已存在就不覆盖, 免得把在用的证书换掉导致对端连不上
if [ -s "$OUT/ca.pem" ] && [ "$FORCE" != "1" ]; then
  ok "已有 $OUT/ca.pem, 不覆盖(FORCE=1 可强制重生成)"
  info "想重新生成: sudo FORCE=1 bash gen-certs.sh"
  exit 0
fi

info "生成 CA($CA_CN, $DAYS 天)"
openssl genrsa -out "$TMP/ca.key" 4096 2>/dev/null || die "CA 私钥生成失败"
openssl req -x509 -new -key "$TMP/ca.key" -sha256 -days "$DAYS" \
  -subj "/CN=$CA_CN" -out "$TMP/ca.pem" 2>/dev/null || die "CA 自签失败"

# 签一张叶子证书: $1=CN $2=DNS $3=key 输出 $4=cert 输出
issue() {
  local cn="$1" dns="$2" key="$3" crt="$4"
  local ext="$TMP/ext.cnf"
  openssl genrsa -out "$key" 3072 2>/dev/null || die "私钥生成失败: $cn"
  chmod 600 "$key"
  openssl req -new -key "$key" -subj "/CN=$cn" -out "$TMP/req.csr" 2>/dev/null \
    || die "CSR 生成失败: $cn"
  # SAN 里放 email/DNS: strongSwan 用连接里的 id 去比对 SAN, 只写 CN 会比对不上
  printf 'basicConstraints = CA:FALSE\n' > "$ext"
  printf 'keyUsage = digitalSignature, keyEncipherment\n' >> "$ext"
  printf 'extendedKeyUsage = serverAuth, clientAuth\n' >> "$ext"
  printf 'subjectAltName = DNS:%s, email:%s\n' "$dns" "$cn" >> "$ext"
  openssl x509 -req -in "$TMP/req.csr" -CA "$TMP/ca.pem" -CAkey "$TMP/ca.key" \
    -CAcreateserial -days "$DAYS" -sha256 -extfile "$ext" -out "$crt" 2>/dev/null \
    || die "签发失败: $cn"
  chmod 644 "$crt"
}

info "签服务器证书($SRV_CN)"
issue "$SRV_CN" "$SRV_DNS" "$TMP/gateway.key" "$TMP/gateway.pem"
info "签客户端证书($CLI_CN)"
issue "$CLI_CN" "$CLI_DNS" "$TMP/peer.key" "$TMP/peer.pem"

# 自检: 证书与私钥必须配得上, 否则 charon 起不来
for n in gateway peer; do
  mkdir -p "$OUT/x509" "$OUT/private" "$OUT/x509ca"
  cp -f "$TMP/$n.pem" "$OUT/x509/$n.pem"
  cp -f "$TMP/$n.key" "$OUT/private/$n.key"
  chmod 644 "$OUT/x509/$n.pem"
  chmod 600 "$OUT/private/$n.key"
  C=$(openssl x509 -noout -modulus -in "$OUT/x509/$n.pem" 2>/dev/null | openssl sha256 2>/dev/null)
  K=$(openssl rsa -noout -modulus -in "$OUT/private/$n.key" 2>/dev/null | openssl sha256 2>/dev/null)
  [ "$C" = "$K" ] || die "$n 的证书与私钥不匹配"
  ok "$n.pem / $n.key 匹配, 私钥权限 600"
done
cp -f "$TMP/ca.pem" "$OUT/x509ca/ca.pem"
chmod 644 "$OUT/x509ca/ca.pem"
ok "CA 已装到 $OUT/x509ca/ca.pem"

echo
info "对端要拷贝走: $OUT/x509/peer.pem 与 $OUT/private/peer.key, 以及 $OUT/x509ca/ca.pem"
info "自检: openssl x509 -in $OUT/x509/gateway.pem -noout -subject -dates"
info "隧道用: sudo AUTH=cert bash install-ipsec.sh"

rm -rf "$TMP"
