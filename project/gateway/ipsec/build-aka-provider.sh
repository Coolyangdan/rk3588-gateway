#!/usr/bin/env bash
# ============================================================
# build-aka-provider.sh —— 在 RK3588 板上从源码编两个发行版没打包的插件
#
# 为什么需要这个脚本:
#   Debian/Ubuntu 的 libcharon-extra-plugins 给了 eap-aka.so(协议骨架),
#   但没给"SIM 提供者": eap-aka 要拿到 K/OPc 才能算 MILENAGE 鉴权向量,
#   提供者插件只有源码里才有:
#       src/libcharon/plugins/eap_aka_3gpp   —— 吃 secrets 里的二进制 K+OPc(软 SIM)
#       src/libcharon/plugins/eap_sim_pcsc   —— 吃 USB 读卡器里的实体 SIM
#   本脚本编 eap_aka_3gpp(软 SIM 方案, 板上不需要读卡器)。
#   顺手把 eap_mschapv2 也编出来(发行版同样不打包)。
#
# 关键前提: 源码版本必须和板上已装的 strongSwan 版本一致, 否则插件 ABI 不匹配,
#           charon 会报 "plugin ... failed to load"。脚本会强制校验。
#
# 用法:
#   sudo SRC_TARBALL=/root/strongswan-5.9.5.tar.gz bash build-aka-provider.sh
#   sudo SRC_URL=https://download.strongswan.org/strongswan-5.9.5.tar.gz bash build-aka-provider.sh
#   sudo DRY_RUN=1 bash build-aka-provider.sh        # 只打印要做什么
#
# 首次跑会比较久(下源码 + configure + make, RK3588 八核约 5~10 分钟)。
# ============================================================
set -o pipefail

SWAN_VER=$STRONGSWAN_VER
[ -n "$SWAN_VER" ] || SWAN_VER=5.9.5
SRC_TARBALL=$SRC_TARBALL
[ -n "$SRC_TARBALL" ] || SRC_TARBALL=/root/strongswan-$SWAN_VER.tar.gz
SRC_URL=$SRC_URL
[ -n "$SRC_URL" ] || SRC_URL=https://download.strongswan.org/strongswan-$SWAN_VER.tar.gz
BUILD_DIR=$BUILD_DIR
[ -n "$BUILD_DIR" ] || BUILD_DIR=/root/strongswan-build
PLUG_DIR=$PLUG_DIR
[ -n "$PLUG_DIR" ] || PLUG_DIR=/usr/lib/ipsec/plugins
CHARON_CONF=$CHARON_CONF
[ -n "$CHARON_CONF" ] || CHARON_CONF=/etc/strongswan.d/charon
JOBS=$JOBS
[ -n "$JOBS" ] || JOBS=$(nproc 2>/dev/null)
[ -n "$JOBS" ] || JOBS=4
FORCE=$FORCE
[ -n "$FORCE" ] || FORCE=0
DRY_RUN=$DRY_RUN
[ -n "$DRY_RUN" ] || DRY_RUN=0

ok()   { echo "  [OK]   $*"; }
info() { echo "  [--]   $*"; }
warn() { echo "  [WARN] $*"; }
die()  { echo "  [FAIL] $*" >&2; exit 1; }
run()  { if [ "$DRY_RUN" = "1" ]; then echo "  [dry]  $*"; else eval "$*" || die "命令失败: $*"; fi; }
step() { echo; echo "== $* =="; }

need_root() {
  if [ "$DRY_RUN" = "1" ]; then return 0; fi
  [ "$(id -u)" = "0" ] || die "需要 root: sudo bash build-aka-provider.sh"
}

installed_ver() {
  V=$(ipsec version 2>/dev/null | sed -n 's/.*U\([0-9][0-9.]*\).*/\1/p' | head -1)
  if [ -z "$V" ]; then
    V=$(dpkg-query -W -f='%V' strongswan 2>/dev/null | tr -d ' ')
  fi
  echo "$V"
}

# ---------- 1/7 版本一致性 ----------
check_ver() {
  step "1/7 版本一致性"
  V=$(installed_ver)
  if [ -z "$V" ]; then
    warn "读不到已装 strongSwan 版本(ipsec version 无输出); 若还没装, 先跑 install-ipsec.sh"
  else
    info "板上已装: strongSwan $V ; 本脚本要编: $SWAN_VER"
    if [ "$V" != "$SWAN_VER" ]; then
      if [ "$FORCE" = "1" ]; then
        warn "版本不一致, 但 FORCE=1, 继续(极可能 charon 拒绝加载)"
      else
        die "版本不一致会 ABI 不匹配。改用匹配的源码: SRC_TARBALL=/path/strongswan-$V.tar.gz bash build-aka-provider.sh (或 FORCE=1 强行继续)"
      fi
    else
      ok "版本一致"
    fi
  fi
}

# ---------- 2/7 依赖包 ----------
need_pkg() {
  if command -v gcc >/dev/null 2>&1 && command -v make >/dev/null 2>&1 && command -v pkg-config >/dev/null 2>&1 && [ -f /usr/include/openssl/ssl.h ]; then
    ok "编译工具链齐(gcc/make/pkg-config/openssl 头文件)"
    return 0
  fi
  info "缺编译依赖, 尝试 apt-get 安装"
  run "apt-get update -qq" || true
  run "DEBIAN_FRONTEND=noninteractive apt-get install -y build-essential pkg-config libssl-dev bison flex"     || die "apt-get 装依赖失败(检查网络/源), 需要人工装: build-essential pkg-config libssl-dev bison flex"
}

# ---------- 3/7 源码 ----------
get_src() {
  step "2/7 取源码 $SWAN_VER"
  SRC_DIR=$BUILD_DIR/strongswan-$SWAN_VER
  if [ -f "$SRC_DIR/configure" ]; then
    ok "源码已解压: $SRC_DIR"
    return 0
  fi
  if [ ! -f "$SRC_TARBALL" ]; then
    info "本地没有 $SRC_TARBALL, 尝试下载 $SRC_URL"
    run "mkdir -p $BUILD_DIR"
    if command -v curl >/dev/null 2>&1; then
      run "curl -fL --retry 2 -o $SRC_TARBALL $SRC_URL" || die "下载失败: 可手工把 tarball 拷到 $SRC_TARBALL 再跑"
    elif command -v wget >/dev/null 2>&1; then
      run "wget -O $SRC_TARBALL $SRC_URL" || die "下载失败: 可手工把 tarball 拷到 $SRC_TARBALL 再跑"
    else
      die "既没 curl 也没 wget; 请手工放好 $SRC_TARBALL"
    fi
  else
    ok "tarball: $SRC_TARBALL"
  fi
  run "mkdir -p $BUILD_DIR"
  run "tar -xzf $SRC_TARBALL -C $BUILD_DIR" || die "解压失败: 用 tar -tzf $SRC_TARBALL | head 确认文件是否完整"
  if [ "$DRY_RUN" = "1" ]; then return 0; fi
  [ -f "$SRC_DIR/configure" ] || die "解压后没找到 $SRC_DIR/configure, 检查 tarball 顶层目录名"
  ok "源码: $SRC_DIR"
}

# ---------- 4/7 configure ----------
do_configure() {
  step "3/7 configure(只关心两个插件, 其余用默认值)"
  if [ -f "$SRC_DIR/config.status" ] && [ "$FORCE" != "1" ]; then
    ok "已 configure 过(要重配: FORCE=1)"
    return 0
  fi
  info "开关: --enable-eap-aka --enable-eap-aka-3gpp --enable-eap-mschapv2"
  info "缺依赖的非关键插件会被 configure 自动关掉, 不影响我们要的两个"
  if [ "$DRY_RUN" = "1" ]; then
    echo "  [dry]  cd $SRC_DIR && ./configure --prefix=/usr --sysconfdir=/etc --enable-eap-aka --enable-eap-aka-3gpp --enable-eap-mschapv2"
    return 0
  fi
  LOG=$BUILD_DIR/configure.log
  ( cd "$SRC_DIR" && ./configure --prefix=/usr --sysconfdir=/etc       --enable-eap-aka --enable-eap-aka-3gpp --enable-eap-mschapv2 ) > "$LOG" 2>&1     || { tail -25 "$LOG"; die "configure 失败, 完整日志: $LOG"; }
  grep -E 'EAP-AKA 3GPP|EAP-MSCHAPv2|eap-aka-3gpp|eap-mschapv2' "$LOG" | head -6
  ok "configure 完成(日志 $LOG)"
}

# ---------- 5/7 make ----------
do_make() {
  step "4/7 make -j$JOBS(这一步最久)"
  if [ "$DRY_RUN" = "1" ]; then
    echo "  [dry]  cd $SRC_DIR && make -j$JOBS"
    return 0
  fi
  LOG=$BUILD_DIR/make.log
  ( cd "$SRC_DIR" && make -j"$JOBS" ) > "$LOG" 2>&1     || {
      tail -30 "$LOG"
      echo
      info "如果是某个无关插件缺依赖导致整体失败, 可以只编需要的目录:"
      info "  cd $SRC_DIR && make -C src/libstrongswan && make -C src/libcharon"
      info "  make -C src/libcharon/plugins/eap_aka_3gpp && make -C src/libcharon/plugins/eap_mschapv2"
      die "make 失败, 完整日志: $LOG"
    }
  ok "make 完成(日志 $LOG)"
}

# ---------- 6/7 安装 .so + 打开插件开关 ----------
install_plugins() {
  step "5/7 安装插件到 $PLUG_DIR"
  if [ "$DRY_RUN" = "1" ]; then
    echo "  [dry]  cp <make产物>/.libs/libstrongswan-eap-aka-3gpp.so $PLUG_DIR/"
    echo "  [dry]  cp <make产物>/.libs/libstrongswan-eap-mschapv2.so $PLUG_DIR/"
    return 0
  fi
  run "mkdir -p $PLUG_DIR"
  N=0
  for name in eap-aka-3gpp eap-mschapv2; do
    F=$(find "$SRC_DIR" -name "libstrongswan-$name.so" -path '*.libs*' 2>/dev/null | head -1)
    if [ -z "$F" ]; then
      F=$(find "$SRC_DIR" -name "libstrongswan-$name.so" 2>/dev/null | head -1)
    fi
    if [ -z "$F" ]; then
      warn "没找到 libstrongswan-$name.so(可能 configure 没启用), 跳过"
      continue
    fi
    info "$name <= $F"
    run "cp -f $F $PLUG_DIR/libstrongswan-$name.so"
    run "chmod 755 $PLUG_DIR/libstrongswan-$name.so"
    N=$((N+1))
  done
  [ "$N" -gt 0 ] || die "一个插件都没装上; 看 configure.log 里 eap-aka-3gpp / eap-mschapv2 是否被 enabled"
  ok "装了 $N 个插件"
}

# ---------- 7/7 打开插件 + 重启验证 ----------
enable_plugins() {
  step "6/7 打开插件并重启 charon"
  CONF=$CHARON_CONF/90-eap-aka-3gpp.conf
  if [ "$DRY_RUN" = "1" ]; then
    echo "  [dry]  写 $CONF: eap-aka-3gpp{load=yes} / eap-mschapv2{load=yes}"
    return 0
  fi
  run "mkdir -p $CHARON_CONF"
  cat > "$CONF" <<'EOF'
# 由 build-aka-provider.sh 生成: 打开源码编出来的两个插件
eap-aka-3gpp {
    load = yes
}
eap-mschapv2 {
    load = yes
}
EOF
  run "chmod 644 $CONF"
  ok "插件开关: $CONF"
  run "systemctl restart strongswan" || die "strongswan 起不来: journalctl -u strongswan -n 50"
  sleep 2
}

verify() {
  step "7/7 验证"
  if [ "$DRY_RUN" = "1" ]; then
    info "dry-run 结束"
    return 0
  fi
  FAIL=0
  for name in eap-aka-3gpp eap-mschapv2; do
    if [ -f "$PLUG_DIR/libstrongswan-$name.so" ]; then
      ok "文件在: $PLUG_DIR/libstrongswan-$name.so"
    else
      warn "文件不在: $PLUG_DIR/libstrongswan-$name.so"
      FAIL=1
    fi
  done
  if command -v swanctl >/dev/null 2>&1; then
    HIT=$(swanctl --list-plugins 2>/dev/null | grep -ci 'aka-3gpp\|mschapv2')
    if [ -n "$HIT" ] && [ "$HIT" != "0" ]; then
      ok "charon 已加载(swanctl --list-plugins 命中 $HIT 行)"
    else
      warn "swanctl --list-plugins 没看到这两个插件; 看 journalctl -u strongswan -n 50 | grep -i plugin"
      FAIL=1
    fi
  fi
  echo
  echo "================ 结果 ================"
  if [ "$FAIL" = "0" ]; then
    ok "软 SIM 提供者就绪。下一步:"
    info "  sudo bash auth-matrix.sh          # 应看到 eap-aka = READY(还需要密钥)"
    info "  sudo AUTH=eap-aka MODE=initiator EAP_ID=<IMSI> REMOTE_GW=<对端IP> \\"
    info "       AKA_IMSI=<IMSI> AKA_K=<32hex> AKA_OPC=<32hex> bash install-ipsec.sh"
  else
    warn "有项目没通过, 按上面提示排查(常见: ABI 不匹配 / plugins 目录不是 $PLUG_DIR)"
    info "改 PLUG_DIR 重跑: sudo PLUG_DIR=/usr/lib/aarch64-linux-gnu/ipsec/plugins bash build-aka-provider.sh"
  fi
}

need_root
check_ver
need_pkg
get_src
do_configure
do_make
install_plugins
enable_plugins
verify
