#!/usr/bin/env bash
# ============================================================
# collect-modules.sh -- 云机上把 IPsec 内核模块收集成"可整体搬走"的包
#
# 用法: bash collect-modules.sh [kernel构建目录] [输出目录] [期望内核版本]
#   默认 KDIR=/root/atk_dlrk3588_linux6.12/kernel-6.12  OUT=/root/ipsec-ko
#   第三个参数填板端 uname -r(如 6.12.69); 给了就强校验, 不一致直接退出
#
# 产物:
#   $OUT/                       12 个 .ko 扁平摆放(install-ipsec.sh 的 MOD_SRC 就吃这种)
#   <dir>/ipsec-ko-<ver>.tar.gz 整体打包
#   <同目录>.sha256             板上 sha256sum -c 用
#   $OUT/manifest.txt           文件名/字节数/sha256/vermagic
#
# 说明: ./build.sh kernel 里已经跑过 make modules, 这里只收集+校验, 不再编译
# ============================================================
set -o pipefail

KDIR=$1
OUT=$2
EXPECT_VER=$3

if [ -z "$KDIR" ]; then KDIR=/root/atk_dlrk3588_linux6.12/kernel-6.12; fi
if [ -z "$OUT" ]; then OUT=/root/ipsec-ko; fi

ok()   { echo "  [OK]   $*"; }
info() { echo "  [--]   $*"; }
die()  { echo "  [FAIL] $*" >&2; exit 1; }

# 12 个: IPv4/IPv6 ESP+AH、authenc 家族、xt_esp、filter 表
# (geniv/echainiv/authencesn 是 authenc 的伴生模块, 一起带上省得板上缺依赖)
MODS="net/ipv4/esp4.ko net/ipv4/ah4.ko net/ipv6/esp6.ko net/ipv6/ah6.ko"
MODS="$MODS crypto/authenc.ko crypto/authencesn.ko crypto/seqiv.ko crypto/xcbc.ko"
MODS="$MODS crypto/geniv.ko crypto/echainiv.ko"
MODS="$MODS net/netfilter/xt_esp.ko net/ipv4/netfilter/iptable_filter.ko"

echo "============================================================"
echo " 收集 IPsec 内核模块"
echo " 构建目录: $KDIR"
echo " 输出目录: $OUT"
echo "============================================================"

[ -d "$KDIR" ] || die "构建目录不存在: $KDIR"
[ -f "$KDIR/net/ipv4/esp4.ko" ] || die "$KDIR 下没有 net/ipv4/esp4.ko —— 先跑 ./build.sh kernel"

MISS=""
for m in $MODS; do
  [ -f "$KDIR/$m" ] || MISS="$MISS $m"
done
[ -z "$MISS" ] || die "缺这些 .ko:$MISS  (defconfig 里对应 CONFIG 是不是没开成 =m?)"

rm -rf "$OUT"
mkdir -p "$OUT"
for m in $MODS; do
  cp -f "$KDIR/$m" "$OUT/"
  info "收集 $(basename "$m")"
done

echo
echo "== vermagic 校验 =="
VER=""
BAD=""
for f in "$OUT"/*.ko; do
  v=$(modinfo -F vermagic "$f" 2>/dev/null)
  if [ -z "$v" ]; then
    BAD="$BAD $(basename "$f")(取不到)"
    continue
  fi
  if [ -z "$VER" ]; then VER=$v; fi
  if [ "$v" != "$VER" ]; then
    BAD="$BAD $(basename "$f")($v)"
  fi
done
[ -n "$VER" ] || die "一个 vermagic 都没取到 —— 本机没有 modinfo? 先 apt-get install -y kmod"
[ -z "$BAD" ] || die "vermagic 不一致(模块不是同一内核编出来的):$BAD"
ok "全部模块 vermagic 一致: $VER"

KVER=$(printf '%s' "$VER" | awk '{print $1}')
echo "     板端 uname -r 必须等于: $KVER"

if [ -n "$EXPECT_VER" ] && [ "$EXPECT_VER" != "$KVER" ]; then
  die "模块 vermagic 是 $KVER, 但你要装到 $EXPECT_VER 的板子 —— 会 invalid module format, 不要装"
fi

echo
echo "== 打包 =="
DIR=$(dirname "$OUT")
NAME=$(basename "$OUT")
TARBALL="$DIR/$NAME-$KVER.tar.gz"
rm -f "$TARBALL" "$TARBALL.sha256"
tar czf "$TARBALL" -C "$OUT" .
( cd "$DIR" && sha256sum "$(basename "$TARBALL")" > "$(basename "$TARBALL").sha256" )
ok "打包: $TARBALL"
ok "校验: $TARBALL.sha256"

MAN="$OUT/manifest.txt"
: > "$MAN"
echo "# generated: $(date '+%F %T')" >> "$MAN"
echo "# source:    $KDIR" >> "$MAN"
echo "# vermagic:  $VER" >> "$MAN"
for f in "$OUT"/*.ko; do
  SZ=$(wc -c < "$f" | tr -d ' ')
  SH=$(sha256sum "$f" | awk '{print $1}')
  printf '%s\t%s\t%s\t%s\n' "$(basename "$f")" "$SZ" "$SH" "$VER" >> "$MAN"
done
info "manifest: $MAN"

echo
echo "== 下一步 =="
echo "  1) 传板: scp $TARBALL $TARBALL.sha256 root@<板子IP>:/tmp/"
echo "  2) 板上: cd /tmp && sha256sum -c $(basename "$TARBALL").sha256 && uname -r"
echo "  3) 板上装: sudo MOD_SRC=/tmp/ipsec-ko bash install-ipsec.sh ..."
echo "     (先 mkdir -p /tmp/ipsec-ko && tar xzf 包 -C /tmp/ipsec-ko)"
