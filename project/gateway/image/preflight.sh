#!/bin/bash
# ============================================================
# preflight.sh -- rootfs 出厂前体检(不依赖板子, 在构建机上跑)
# 校验: manifest.json 声明的路径/包/模块/插件/模型/unit/版本键 +
#       镜像卫生(无 qemu、无 policy-rc.d、无残余密钥、无 __pycache__、LF、可执行位)
# 退出码: 0 全绿(可有 WARN) / 1 有 FAIL / 2 用法错误
# 用法: bash preflight.sh --root /path/to/binary [--manifest ./manifest.json] [--json]
# ============================================================
set -o pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=""
MANIFEST=$HERE/manifest.json
JSON=0
KREL=6.12.69

while [ $# -gt 0 ]; do
  arg=$1
  case "$arg" in
    --root=*) ROOT=$(printf '%s' "$arg" | sed 's/^--root=//') ;;
    --root)
      shift
      [ $# -gt 0 ] || { printf '缺少 --root 的参数\n' >&2; exit 2; }
      ROOT=$1 ;;
    --manifest=*) MANIFEST=$(printf '%s' "$arg" | sed 's/^--manifest=//') ;;
    --manifest)
      shift
      [ $# -gt 0 ] || { printf '缺少 --manifest 的参数\n' >&2; exit 2; }
      MANIFEST=$1 ;;
    --krel=*) KREL=$(printf '%s' "$arg" | sed 's/^--krel=//') ;;
    --json) JSON=1 ;;
    -h|--help) sed -n '3,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) printf '未知参数: %s\n' "$arg" >&2; exit 2 ;;
  esac
  shift
done

[ -n "$ROOT" ] || { printf '缺少 --root\n' >&2; exit 2; }
[ -d "$ROOT" ] || { printf 'rootfs 不存在: %s\n' "$ROOT" >&2; exit 2; }
[ -f "$MANIFEST" ] || { printf 'manifest 不存在: %s\n' "$MANIFEST" >&2; exit 2; }

N_OK=0
N_FAIL=0
N_WARN=0
N_SKIP=0
FAILS=""
WARNS=""

ok() { N_OK=$((N_OK + 1)); [ "$JSON" = "1" ] || printf '  [ OK ] %s\n' "$*"; }
fail() {
  N_FAIL=$((N_FAIL + 1))
  FAILS="$FAILS\\n  - $*"
  [ "$JSON" = "1" ] || printf '  [FAIL] %s\n' "$*" >&2
}
warn() {
  N_WARN=$((N_WARN + 1))
  WARNS="$WARNS\\n  - $*"
  [ "$JSON" = "1" ] || printf '  [WARN] %s\n' "$*" >&2
}
skip() { N_SKIP=$((N_SKIP + 1)); [ "$JSON" = "1" ] || printf '  [skip] %s\n' "$*"; }
sec() { [ "$JSON" = "1" ] || printf '\n== %s ==\n' "$*"; }

# manifest 解析委托给 python3(构建机必有; 没 python3 就降级为内置清单)
PYOK=1
command -v python3 >/dev/null 2>&1 || PYOK=0

parse_manifest() {
  # 输出行格式: kind<TAB>a<TAB>b<TAB>c
  python3 - "$MANIFEST" <<'PY'
import json, sys
p = sys.argv[1]
try:
    m = json.load(open(p, encoding='utf-8'))
except Exception as e:
    sys.stderr.write('manifest 解析失败: %s\n' % e)
    sys.exit(3)
def emit(*a):
    print('\t'.join('' if x is None else str(x) for x in a))
for k in m.get('apt_packages', []):
    emit('pkg', k)
for k in m.get('kernel_modules', []):
    emit('mod', k)
for k in m.get('modules_load', []):
    emit('modload', k)
for k in m.get('ipsec_plugins', []):
    emit('plugin', k)
for k in m.get('models', []):
    emit('model', k)
for k in m.get('vendor_packages', []):
    emit('vendor', k)
for k in m.get('systemd_units', []):
    emit('unit', k)
for k in m.get('release_keys', []):
    emit('relkey', k)
rp = m.get('required_paths', [])
for item in rp:
    if isinstance(item, str):
        emit('path', item, '', '')
    else:
        emit('path', item.get('path', ''), item.get('mode', ''),
             'optional' if item.get('optional') else '')
for k in m.get('refuse_if_present', []):
    emit('refuse', k)
PY
}

sec "0. 基础"
if [ -f "$ROOT/etc/os-release" ]; then
  osname=$(sed -n 's/^PRETTY_NAME=//p' "$ROOT/etc/os-release" | tr -d '"')
  ok "os-release: $osname"
else
  fail "缺 etc/os-release, $ROOT 不是 Ubuntu rootfs"
fi
for d in lib bin sbin; do
  if [ -L "$ROOT/$d" ]; then ok "/$d 是软链 -> $(readlink "$ROOT/$d")"; else fail "/$d 未 usr-merge(仍是真目录)"; fi
done
if [ -x "$ROOT/usr/bin/python3" ]; then ok "/usr/bin/python3 存在"; else fail "/usr/bin/python3 缺失"; fi

if [ "$PYOK" = "1" ]; then
  CHECKS=$(parse_manifest 2>"$HERE/.preflight-parse.err")
  rc=$?
  if [ "$rc" != "0" ] || [ -z "$CHECKS" ]; then
    fail "manifest 解析失败(见 $HERE/.preflight-parse.err)"
    CHECKS=""
  else
    ok "manifest 解析: $(printf '%s\n' "$CHECKS" | wc -l) 条声明"
  fi
  rm -f "$HERE/.preflight-parse.err"
else
  warn "构建机没有 python3, 跳过 manifest 声明校验(只做通用体检)"
  CHECKS=""
fi

# ---- 按 kind 逐条校验 ----
dpkg_installed() {
  # 在 status 文件里找 Package 与 Status 相邻块
  awk -v want="$1" '
    BEGIN { RS=""; FS="\n" }
    {
      p=""; s=""
      for (i = 1; i <= NF; i++) {
        if ($i ~ /^Package: /) { p = substr($i, 10) }
        if ($i ~ /^Status: /) { s = substr($i, 9) }
      }
      if (p == want && s ~ /install ok installed/) { found = 1 }
    }
    END { exit (found ? 0 : 1) }
  ' "$ROOT/var/lib/dpkg/status" 2>/dev/null
}

sec "1. apt 包"
if [ -f "$ROOT/var/lib/dpkg/status" ]; then
  for p in $(printf '%s\n' "$CHECKS" | awk -F'\t' '$1=="pkg" {print $2}'); do
    if dpkg_installed "$p"; then ok "包 $p"; else fail "包 $p 未安装"; fi
  done
else
  fail "缺 var/lib/dpkg/status, 无法核对包"
fi

sec "2. 内核模块"
MODDIR=$ROOT/lib/modules/$KREL
for m in $(printf '%s\n' "$CHECKS" | awk -F'\t' '$1=="mod" {print $2}'); do
  if [ -f "$MODDIR/extra/$m.ko" ]; then
    vm=$(modinfo -F vermagic "$MODDIR/extra/$m.ko" 2>/dev/null | awk '{print $1}')
    if [ -z "$vm" ]; then warn "$m.ko 在位(modinfo 读不出 vermagic)"; 
    elif [ "$vm" = "$KREL" ]; then ok "$m.ko vermagic=$vm"
    else fail "$m.ko vermagic=$vm != $KREL(板端会 invalid module format)"; fi
  else
    fail "缺模块 $m.ko($MODDIR/extra)"
  fi
done
BIN=$ROOT/lib/modules/$KREL/modules.dep.bin
if [ ! -s "$BIN" ]; then
  if [ -f "$ROOT/etc/gateway/need-depmod" ]; then
    warn "modules.dep.bin 缺失或为空(有 etc/gateway/need-depmod, 首启 provision 会重建)"
  else
    fail "缺 modules.dep.bin 或为空(kmod 不读文本 modules.dep, 开机 modprobe 会失败)"
  fi
elif grep -aq 'extra/esp4' "$BIN"; then
  ok "modules.dep.bin 已收录 extra 模块"
else
  if [ -f "$ROOT/etc/gateway/need-depmod" ]; then
    warn "modules.dep.bin 未收录 extra(有 etc/gateway/need-depmod, 首启会重建)"
  else
    fail "modules.dep.bin 未收录 extra/esp4.ko(开机 modprobe 会失败)"
  fi
fi
if [ -f "$ROOT/lib/modules/$KREL/modules.dep" ]; then
  nmiss=$(grep -c 'extra/.*\.ko' "$ROOT/lib/modules/$KREL/modules.dep" 2>/dev/null || true)
  if [ "$nmiss" != "0" ]; then ok "modules.dep 已收录 extra 模块($nmiss 条)"; else warn "modules.dep 里没有 extra/*.ko($(wc -l < "$ROOT/lib/modules/$KREL/modules.dep" 2>/dev/null || echo 0) 行, depmod 没跑?)"; fi
else
  warn "缺 modules.dep, 开机 modprobe 会失败"
fi
if [ -f "$ROOT/etc/modules-load.d/ipsec.conf" ]; then
  nb=0
  for m in $(printf '%s\n' "$CHECKS" | awk -F'\t' '$1=="modload" {print $2}'); do
    grep -qx "$m" "$ROOT/etc/modules-load.d/ipsec.conf" || { fail "modules-load.d 缺 $m"; nb=$((nb + 1)); }
  done
  [ "$nb" = "0" ] && ok "modules-load.d/ipsec.conf 覆盖全部开机模块"
else
  fail "缺 etc/modules-load.d/ipsec.conf(重启后 IPsec 模块不会自动加载)"
fi

sec "3. strongSwan 插件"
PLUGDIR=$ROOT/usr/lib/ipsec/plugins
for so in $(printf '%s\n' "$CHECKS" | awk -F'\t' '$1=="plugin" {print $2}'); do
  if [ -f "$PLUGDIR/$so" ]; then
    m=$(od -An -tx1 -j18 -N2 "$PLUGDIR/$so" 2>/dev/null | tr -d ' \n')
    if [ "$m" = "b700" ]; then ok "插件 $so (aarch64)"; else fail "插件 $so 架构不是 aarch64($m)"; fi
  else
    warn "插件 $so 不在位(该认证方式不可用)"
  fi
done
for c in eap-aka eap-mschapv2; do
  f=$ROOT/etc/strongswan.d/charon/$c.conf
  if [ -f "$f" ]; then
    if grep -q 'load *= *yes' "$f"; then ok "charon/$c.conf load=yes"; else fail "charon/$c.conf 没写 load = yes"; fi
  else
    warn "缺 etc/strongswan.d/charon/$c.conf"
  fi
done
if [ -x "$ROOT/usr/sbin/charon-systemd" ] || [ -f "$ROOT/usr/lib/ipsec/charon-systemd" ]; then
  ok "charon-systemd 二进制在位"
else
  warn "没看到 charon-systemd(检查 charon-systemd 包)"
fi

sec "4. 网关程序与模型"
GW=$ROOT/opt/gateway
for f in control_service.py uplink_service.py detect_service.py common.py detector.py; do
  if [ -f "$GW/$f" ]; then ok "$f"; else fail "缺 /opt/gateway/$f"; fi
done
for f in control_service.py uplink_service.py detect_service.py; do
  if [ -f "$GW/$f" ] && [ -x "$ROOT/usr/bin/python3" ]; then
    $ROOT/usr/bin/python3 -c "pass" >/dev/null 2>&1 || true
  fi
done
for m in $(printf '%s\n' "$CHECKS" | awk -F'\t' '$1=="model" {print $2}'); do
  if [ -f "$GW/models/$m" ]; then ok "模型 $m($(wc -c < "$GW/models/$m") 字节)"; else warn "缺模型 $m"; fi
done
for v in $(printf '%s\n' "$CHECKS" | awk -F'\t' '$1=="vendor" {print $2}'); do
  if [ -e "$GW/vendor/$v" ]; then ok "vendor $v"; else fail "缺 /opt/gateway/vendor/$v(pip 依赖未解包)"; fi
done
if [ -d "$GW/ipsec" ] && [ -f "$GW/ipsec/install-ipsec.sh" ]; then
  ok "ipsec 运维脚本在位($(ls "$GW/ipsec" | wc -l) 个)"
else
  warn "缺 /opt/gateway/ipsec/install-ipsec.sh"
fi
npc=$(find "$GW" -name '__pycache__' -type d 2>/dev/null | wc -l)
if [ "$npc" = "0" ]; then ok "无 __pycache__"; else warn "有 $npc 个 __pycache__ 目录"; fi

sec "5. systemd unit"
for u in $(printf '%s\n' "$CHECKS" | awk -F'\t' '$1=="unit" {print $2}'); do
  base=$u
  # service 原样，timer 原样；只有没写后缀的简写才补 .service
  case "$u" in *.service|*.timer) : ;; *) base=$u.service ;; esac
  if [ -f "$ROOT/etc/systemd/system/$base" ] || [ -f "$ROOT/lib/systemd/system/$base" ] || [ -f "$ROOT/usr/lib/systemd/system/$base" ]; then
    if [ -L "$ROOT/etc/systemd/system/multi-user.target.wants/$base" ] \
       || [ -L "$ROOT/etc/systemd/system/timers.target.wants/$base" ] \
       || [ -L "$ROOT/etc/systemd/system/$base.wants" ]; then
      ok "unit $base 已 enable"
    else
      fail "unit $base 存在但未 enable(开机不会起)"
    fi
  else
    fail "缺 unit $base"
  fi
done

sec "6. 现场配置与身份"
CFG=$ROOT/etc/gateway/config.yaml
if [ -f "$CFG" ]; then
  ok "config.yaml 在位"
  if grep -q 'CHANGE_ME' "$CFG"; then fail "config.yaml 里有 CHANGE_ME 占位符"; fi
  if grep -qE '^\s*psk\s*:\s*\S' "$CFG"; then warn "config.yaml 里出现了明文 psk 字段(证书/PSK 应走 /etc/swanctl)"; fi
  for k in mqtt modbus detect storage vpn; do
    if grep -qE "^$k:" "$CFG"; then ok "config.yaml 段 $k"; else warn "config.yaml 缺段 $k"; fi
  done
else
  fail "缺 etc/gateway/config.yaml"
fi
for f in etc/gateway/netcfg.conf etc/systemd/network/10-lan.network etc/systemd/network/20-wan-wifi.network etc/sysctl.d/61-gateway.conf etc/sysctl.d/60-ipsec.conf etc/iptables/rules.v4 etc/mosquitto/conf.d/gateway.conf; do
  if [ -f "$ROOT/$f" ]; then ok "$f"; else fail "缺 $f"; fi
done
if [ -f "$ROOT/etc/iptables/rules.v4" ]; then
  m=$(stat -c '%a' "$ROOT/etc/iptables/rules.v4" 2>/dev/null || true)
  ok "rules.v4 权限 $m"
  if grep -q 'MASQUERADE' "$ROOT/etc/iptables/rules.v4"; then ok "rules.v4 含 MASQUERADE"; else fail "rules.v4 没有 MASQUERADE(网关不通)"; fi
  if grep -q 'FORWARD DROP' "$ROOT/etc/iptables/rules.v4"; then ok "rules.v4 FORWARD 默认 DROP"; else warn "rules.v4 没有 FORWARD DROP(现场安全性偏低)"; fi
fi
if [ -f "$ROOT/etc/gateway/image-release" ]; then
  for k in $(printf '%s\n' "$CHECKS" | awk -F'\t' '$1=="relkey" {print $2}'); do
    if grep -q "^$k=" "$ROOT/etc/gateway/image-release"; then :; else fail "image-release 缺键 $k"; fi
  done
  ok "image-release 键齐全"
  IV=$(sed -n 's/^image_version=//p' "$ROOT/etc/gateway/image-release")
  ok "image_version=$IV"
else
  fail "缺 etc/gateway/image-release(出厂身份证)"
fi
for f in usr/local/sbin/gateway-provision.sh usr/local/sbin/gateway-netcfg.sh; do
  if [ -x "$ROOT/$f" ]; then ok "$f 可执行"; else fail "$f 缺失或不可执行"; fi
done

sec "7. manifest 声明路径"
for line in $(printf '%s\n' "$CHECKS" | awk -F'\t' '$1=="path" {print NR}' | tr '\n' ' '); do
  rel=$(printf '%s\n' "$CHECKS" | awk -F'\t' -v n="$line" 'NR==n {print $2}')
  mode=$(printf '%s\n' "$CHECKS" | awk -F'\t' -v n="$line" 'NR==n {print $3}')
  opt=$(printf '%s\n' "$CHECKS" | awk -F'\t' -v n="$line" 'NR==n {print $4}')
  full=$ROOT/$rel
  if [ -e "$full" ]; then
    if [ -n "$mode" ]; then
      got=$(stat -c '%a' "$full" 2>/dev/null || true)
      if [ "$got" = "$mode" ]; then ok "$rel ($mode)"; else warn "$rel 权限 $got, 期望 $mode"; fi
    else
      ok "$rel"
    fi
  else
    if [ "$opt" = "optional" ]; then skip "$rel (可选)"; else fail "声明路径缺失: $rel"; fi
  fi
done

sec "8. 镜像卫生"
if [ -e "$ROOT/usr/bin/qemu-aarch64-static" ]; then fail "qemu-aarch64-static 未清出镜像"; else ok "无 qemu-aarch64-static"; fi
if [ -e "$ROOT/usr/sbin/policy-rc.d" ]; then fail "policy-rc.d 未清出镜像(会让板上装包不起服务)"; else ok "无 policy-rc.d"; fi
if [ -e "$ROOT/var/lib/gateway/device.json" ]; then fail "镜像里已有 device.json, 出厂应零密钥"; else ok "无预置 device.json"; fi
if [ -e "$ROOT/etc/swanctl/psk.txt" ]; then fail "镜像里已预置 psk.txt"; else ok "无预置 psk.txt"; fi
for bad in etc/swanctl/private psk; do
  if [ -e "$ROOT/$bad" ]; then warn "镜像里存在 $bad(确认是有意预置)"; fi
done
n_deb=$(ls "$ROOT"/var/cache/apt/archives/*.deb 2>/dev/null | wc -l)
if [ "$n_deb" = "0" ]; then ok "apt 缓存已清"; else warn "apt 缓存还剩 $n_deb 个 deb"; fi
n_crlf=$(find "$ROOT/opt/gateway" -name '*.py' -o -name '*.sh' 2>/dev/null | head -n 50 | xargs -r grep -lU $'\r' 2>/dev/null | wc -l)
if [ "$n_crlf" = "0" ]; then ok "网关脚本无 CRLF"; else fail "$n_crlf 个网关脚本含 CRLF(板上 bash 会报 \$'\\r': command not found)"; fi
n_sym=$(find "$ROOT" -maxdepth 2 -name '*.bake-tmp' 2>/dev/null | wc -l)
if [ "$n_sym" = "0" ]; then ok "无 .bake-tmp 残留"; else fail "有 $n_sym 个 .bake-tmp 残留文件"; fi

sec "8b. manifest 拒绝清单(出厂零密钥/零构建残留)"
for r in $(printf '%s\n' "$CHECKS" | awk -F'\t' '$1=="refuse" {print $2}'); do
  if [ -e "$ROOT/$r" ]; then
    fail "镜像里不该出现: $r"
  else
    ok "干净: 无 $r"
  fi
done

sec "9. 体积"
tot=$(du -sm "$ROOT" 2>/dev/null | awk '{print $1}')
if [ -n "$tot" ]; then
  ok "rootfs 树 $tot MB"
  if [ "$tot" -gt 3400 ]; then warn "rootfs 树 $tot MB, ext4 镜像可能超 4GB(注意分区大小)"; fi
fi

printf '\n===== preflight 汇总: OK %s / WARN %s / FAIL %s / SKIP %s =====\n' "$N_OK" "$N_WARN" "$N_FAIL" "$N_SKIP"
if [ "$JSON" = "1" ]; then
  printf '{"ok":%s,"warn":%s,"fail":%s,"skip":%s}\n' "$N_OK" "$N_WARN" "$N_FAIL" "$N_SKIP"
fi
if [ "$N_FAIL" != "0" ]; then
  printf 'FAIL 清单:%b\n' "$FAILS" >&2
  exit 1
fi
if [ "$N_WARN" != "0" ]; then
  printf 'WARN 清单:%b\n' "$WARNS" >&2
fi
printf '结果: 可以打包\n'
exit 0
