#!/bin/bash
# ============================================================
# bake-rootfs.sh -- 把 IPsec/网关的全部用户态固化进 rootfs 树, 重打 update.img
# 阶段: P0 前置检查 / P1 usr-merge+apt源 / P2 proot+qemu / P3 装包 /
#       P4 内核模块 / P5 strongSwan 插件 / P6 网关三服务+模型+vendor /
#       P7 现场配置(WiFi/sysctl/防火墙/时区/音频/关屏) / P8 provision+netcfg /
#       P9 清理+preflight / PACK 打镜像
# 用法:
#   sudo bash bake-rootfs.sh --env bake.env                 # 全跑并打包
#   sudo bash bake-rootfs.sh --env bake.env --check         # 只体检, 不落盘
#   sudo bash bake-rootfs.sh --env bake.env --stages P3,P4  # 只跑指定阶段
#   sudo bash bake-rootfs.sh --env bake.env --dry-run       # 只打印
#   sudo bash bake-rootfs.sh --rollback=20261208-170000     # 回滚某次合包
# 约定: 全程幂等; 每个被覆盖的文件先备份到 $R/.bake-backup/<ts>/
# ============================================================
set -o pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
GATEWAY_DIR=$(cd "$HERE/.." && pwd)
REPO_DIR=$(cd "$GATEWAY_DIR/../.." && pwd)

ENV_FILE=$HERE/bake.env
DRY_RUN=0
CHECK_ONLY=0
ROLLBACK=""
STAGES_ARG=""
DO_PACK=1
KREL=6.12.69

usage() {
  sed -n '3,20p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
}

while [ $# -gt 0 ]; do
  arg=$1
  case "$arg" in
    --env=*) ENV_FILE=$(printf '%s' "$arg" | sed 's/^--env=//') ;;
    --env)
      shift
      [ $# -gt 0 ] || { printf '[FAIL] --env 后面要跟 bake.env 路径\n' >&2; exit 2; }
      ENV_FILE=$1 ;;
    --stages=*) STAGES_ARG=$(printf '%s' "$arg" | sed 's/^--stages=//') ;;
    --stages)
      shift
      [ $# -gt 0 ] || { printf '[FAIL] --stages 后面要跟阶段列表\n' >&2; exit 2; }
      STAGES_ARG=$1 ;;
    --dry-run) DRY_RUN=1 ;;
    --check) CHECK_ONLY=1 ;;
    --no-pack) DO_PACK=0 ;;
    --rollback=*) ROLLBACK=$(printf '%s' "$arg" | sed 's/^--rollback=//') ;;
    -h|--help) usage ;;
    *) printf '未知参数: %s\n' "$arg" >&2; exit 2 ;;
  esac
  shift
done

if [ -r "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  . "$ENV_FILE"
else
  printf '[FAIL] 找不到 bake.env: %s (先从 bake.env.example 复制)\n' "$ENV_FILE" >&2
  exit 2
fi

STAGE=init
log() { printf '[%s] %s\n' "$STAGE" "$*"; }
ok() { printf '  [ OK ] %s\n' "$*"; }
warn() { printf '  [WARN] %s\n' "$*" >&2; }
die() { printf '  [FAIL] %s\n' "$*" >&2; exit 1; }
run() {
  if [ "$DRY_RUN" = "1" ]; then printf '  [dry] %s\n' "$*"; return 0; fi
  "$@"
}

[ -n "$SDK" ] || die "SDK 未设置(构建机 SDK 目录)"
[ -n "$R" ] || die "R 未设置(rootfs 树)"
[ -n "$KREL" ] || die "KREL 未设置"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# ---------------- 回滚 ----------------
if [ -n "$ROLLBACK" ]; then
  BK=$R/.bake-backup/$ROLLBACK
  [ -d "$BK" ] || { printf '找不到备份目录 %s\n' "$BK" >&2; exit 2; }
  [ -r "$BK/restore.sh" ] || { printf '%s 里没有 restore.sh\n' "$BK" >&2; exit 2; }
  printf '将执行 %s/restore.sh 还原被覆盖的文件\n' "$BK"
  printf '之后需要重跑: cd %s/ubuntu && ./mk-image.sh; cd %s && ./build.sh updateimg\n' "$SDK" "$SDK"
  bash "$BK/restore.sh"
  exit 0
fi

STAMP=$(date +%Y%m%d-%H%M%S)
BK=$R/.bake-backup/$STAMP
CHROOT="proot -0 -r $R -b /dev -b /proc -b /sys -w /root"
MOD_DIR=$R/lib/modules/$KREL/extra
PYVER=""
if [ -n "$GATEWAY_VER" ]; then IMAGE_VERSION_ENV=$GATEWAY_VER; else IMAGE_VERSION_ENV=1.0.0; fi

# ---------------- 通用工具 ----------------
in_root() {
  if [ "$DRY_RUN" = "1" ]; then printf '  [dry] chroot: %s\n' "$*"; return 0; fi
  $CHROOT "$@"
}

enable_unit() {
  u=$1
  if [ -f "$R/etc/systemd/system/$u" ]; then
    tgt=/etc/systemd/system/$u
  elif [ -f "$R/lib/systemd/system/$u" ]; then
    tgt=/lib/systemd/system/$u
  elif [ -f "$R/usr/lib/systemd/system/$u" ]; then
    tgt=/usr/lib/systemd/system/$u
  else
    tpl=$(printf '%s' "$u" | sed 's/@.*//')@.service
    if [ -f "$R/etc/systemd/system/$tpl" ]; then tgt=/etc/systemd/system/$tpl
    elif [ -f "$R/lib/systemd/system/$tpl" ]; then tgt=/lib/systemd/system/$tpl
    elif [ -f "$R/usr/lib/systemd/system/$tpl" ]; then tgt=/usr/lib/systemd/system/$tpl
    fi
    if [ -z "$tgt" ]; then
      warn "unit 不存在, 无法 enable: $u"
      return 1
    fi
  fi
  run mkdir -p "$R/etc/systemd/system/multi-user.target.wants"
  run ln -sf "$tgt" "$R/etc/systemd/system/multi-user.target.wants/$u"
  ok "enable $u"
}

backup_file() {
  rel=$1
  [ -e "$R/$rel" ] || return 0
  if [ "$DRY_RUN" = "1" ]; then printf '  [dry] backup %s\n' "$rel"; return 0; fi
  mkdir -p "$BK/$(dirname "$rel")"
  cp -a "$R/$rel" "$BK/$rel"
  printf 'cp -a "%s/%s" "%s/%s"\n' "$BK" "$rel" "$R" "$rel" >> "$BK/restore.sh"
}

# write_root <rel> <mode>  (内容来自 stdin)
write_root() {
  rel=$1
  mode=$2
  [ -n "$mode" ] || mode=644
  if [ "$DRY_RUN" = "1" ]; then printf '  [dry] write %s (%s)\n' "$rel" "$mode"; cat > /dev/null; return 0; fi
  backup_file "$rel"
  mkdir -p "$R/$(dirname "$rel")"
  cat > "$R/$rel.bake-tmp"
  chmod "$mode" "$R/$rel.bake-tmp"
  mv -f "$R/$rel.bake-tmp" "$R/$rel"
  ok "写 $rel ($mode)"
}

# install_root_file <src> <rel> <mode>
install_root_file() {
  src=$1
  rel=$2
  mode=$3
  [ -n "$mode" ] || mode=644
  [ -f "$src" ] || { warn "源文件不存在: $src"; return 1; }
  if [ "$DRY_RUN" = "1" ]; then printf '  [dry] install %s -> %s (%s)\n' "$src" "$rel" "$mode"; return 0; fi
  backup_file "$rel"
  mkdir -p "$R/$(dirname "$rel")"
  cp -f "$src" "$R/$rel"
  chmod "$mode" "$R/$rel"
  ok "装 $rel ($mode)"
}

elf_arch() {
  m=$(od -An -tx1 -j18 -N2 "$1" 2>/dev/null | tr -d ' \n')
  case "$m" in
    b700) printf 'aarch64' ;;
    3e00) printf 'x86_64' ;;
    *) printf 'unknown' ;;
  esac
}

init_backup() {
  [ "$DRY_RUN" = "1" ] && return 0
  mkdir -p "$BK"
  printf '#!/bin/bash\n# 由 bake-rootfs.sh 生成, 还原 %s 之前的覆盖\nset -e\n' "$STAMP" > "$BK/restore.sh"
  chmod 755 "$BK/restore.sh"
  ok "备份目录 $BK"
}

# ================= P0 前置检查 =================
stage_p0() {
  STAGE=P0
  log "前置检查"
  [ -d "$SDK" ] || die "SDK 不存在: $SDK"
  [ -d "$R" ] || die "rootfs 树不存在: $R (先跑 mk-rootfs-ubuntu.sh)"
  [ -f "$R/etc/os-release" ] || die "$R 不像 rootfs(缺 etc/os-release)"
  [ -x "$R/usr/bin/python3" ] || warn "rootfs 里没有 /usr/bin/python3"
  command -v proot >/dev/null 2>&1 || die "构建机没有 proot"
  command -v curl >/dev/null 2>&1 || die "构建机没有 curl"
  command -v python3 >/dev/null 2>&1 || warn "构建机没有 python3(wheel 解包会跳过)"
  if [ -x /usr/bin/qemu-aarch64-static ]; then
    ok "qemu-aarch64-static 在位"
  elif [ -x "$R/usr/bin/qemu-aarch64-static" ]; then
    ok "rootfs 内已有 qemu-aarch64-static"
  else
    die "缺少 qemu-aarch64-static (apt install qemu-user-static)"
  fi
  free_kb=$(df -Pk "$R" | awk 'NR==2 {print $4}')
  if [ -n "$free_kb" ] && [ "$free_kb" -lt 6291456 ]; then
    warn "rootfs 所在分区仅剩 $((free_kb / 1024))MB, 打包需要 6GB 以上"
  else
    ok "磁盘余量 $free_kb KB"
  fi
  n_ko=$(ls "$MOD_SRC"/*.ko 2>/dev/null | wc -l)
  if [ "$n_ko" -ge 12 ]; then ok "内核模块 $n_ko 个($MOD_SRC)"; else warn "内核模块只有 $n_ko 个($MOD_SRC), P4 会跳过缺失项"; fi
  n_so=$(ls "$PLUGIN_SO"/*.so 2>/dev/null | wc -l)
  if [ "$n_so" -ge 1 ]; then ok "自编插件 $n_so 个($PLUGIN_SO)"; else warn "自编插件目录为空($PLUGIN_SO), P5 只装发行版自带"; fi
  n_model=$(ls "$MODEL_DIR"/*.rknn 2>/dev/null | wc -l)
  if [ "$n_model" -ge 1 ]; then ok "模型 $n_model 个($MODEL_DIR)"; else warn "模型目录为空($MODEL_DIR), P6 会跳过模型"; fi
  if [ -d "$R/.bake-backup" ]; then
    n_bak=$(ls "$R/.bake-backup" | wc -l)
    warn "已有 $n_bak 次合包备份在 $R/.bake-backup (占空间, 确认后可删)"
  fi
  ok "前置检查通过"
}

# ================= P1 usr-merge / apt 源 =================
stage_p1() {
  STAGE=P1
  log "usr-merge 与 apt 源"
  for d in lib bin sbin; do
    if [ -L "$R/$d" ]; then
      ok "/$d 已是软链($(readlink "$R/$d"))"
      continue
    fi
    case "$d" in
      lib) t=usr/lib ;;
      bin) t=usr/bin ;;
      sbin) t=usr/sbin ;;
    esac
    [ -d "$R/$d" ] || continue
    [ -d "$R/$t" ] || run mkdir -p "$R/$t"
    log "合并 /$d -> /$t"
    if [ "$DRY_RUN" != "1" ]; then
      cp -an "$R/$d/." "$R/$t/" 2>/dev/null || true
      rm -rf "$R/$d"
      ln -s "$t" "$R/$d"
    fi
    ok "/$d -> /$t"
  done

  CODENAME=$(sed -n 's/^VERSION_CODENAME=//p' "$R/etc/os-release" | tr -d '"' | head -n 1)
  [ -n "$CODENAME" ] || CODENAME=jammy
  ok "发行版代号 $CODENAME"
  write_root etc/apt/sources.list 644 <<EOF
deb http://ports.ubuntu.com/ubuntu-ports $CODENAME main restricted universe multiverse
deb http://ports.ubuntu.com/ubuntu-ports $CODENAME-updates main restricted universe multiverse
deb http://ports.ubuntu.com/ubuntu-ports $CODENAME-backports main restricted universe multiverse
deb http://ports.ubuntu.com/ubuntu-ports $CODENAME-security main restricted universe multiverse
EOF

  write_root etc/resolv.conf 644 <<'EOF'
nameserver 223.5.5.5
nameserver 8.8.8.8
EOF

  write_root usr/sbin/policy-rc.d 755 <<'EOF'
#!/bin/sh
# 合包时禁止 postinst 拉起服务(构建机容器里没有 systemd)
exit 101
EOF

  if [ -f "$R/var/lib/dpkg/statoverride" ]; then
    n=$(grep -c '^geoclue ' "$R/var/lib/dpkg/statoverride" 2>/dev/null || true)
    if [ "$n" != "0" ]; then
      run sed -i '/^geoclue /d' "$R/var/lib/dpkg/statoverride"
      ok "清掉 $n 条 geoclue statoverride"
    fi
  fi
}

# ================= P2 proot + qemu =================
stage_p2() {
  STAGE=P2
  log "proot/qemu 就绪检测"
  # 宿主没注册 binfmt_misc 时, proot 无法直接执行 aarch64 二进制(报架构为空);
  # 改用 proot -q 显式指定 qemu-user-static 做指令翻译。
  if [ ! -e /proc/sys/fs/binfmt_misc/qemu-aarch64 ]; then
    QEMU_BIN=/usr/bin/qemu-aarch64-static
    if [ -x "$QEMU_BIN" ] && proot --help 2>&1 | grep -q -- '-q'; then
      warn "宿主无 binfmt_misc/qemu-aarch64 注册, 改用 proot -q $QEMU_BIN"
      CHROOT="proot -q $QEMU_BIN -0 -r $R -b /dev -b /proc -b /sys -w /root"
    else
      warn "无 binfmt 且 proot -q 不可用($QEMU_BIN 缺失或 proot 太旧), chroot 冒烟大概率失败"
    fi
  else
    ok "宿主 binfmt_misc 已注册 qemu-aarch64"
  fi
  if [ ! -x "$R/usr/bin/qemu-aarch64-static" ]; then
    src=/usr/bin/qemu-aarch64-static
    [ -x "$src" ] || die "构建机没有 $src"
    run cp -f "$src" "$R/usr/bin/qemu-aarch64-static"
    run chmod 755 "$R/usr/bin/qemu-aarch64-static"
    ok "拷入 qemu-aarch64-static"
  else
    ok "rootfs 内 qemu-aarch64-static 已在"
  fi
  if [ "$DRY_RUN" = "1" ]; then
    warn "dry-run 跳过 chroot 冒烟"
    return 0
  fi
  arch=$($CHROOT dpkg --print-architecture 2>/dev/null)
  if [ "$arch" != "arm64" ]; then
    warn "诊断: binfmt=[$(ls /proc/sys/fs/binfmt_misc 2>/dev/null | tr '\n' ' ')] 宿主=$(uname -m) proot=$(proot --version 2>&1 | head -1)"
    die "chroot 里 dpkg 报架构 $arch, 期望 arm64"
  fi
  ok "chroot dpkg 架构 $arch"
  pyarch=$(elf_arch "$R/usr/bin/python3")
  [ "$pyarch" = "aarch64" ] || warn "rootfs 的 python3 是 $pyarch, 不是 aarch64"
  PYVER=$($CHROOT python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)
  [ -n "$PYVER" ] || PYVER=3.10
  CPVER=$(printf '%s' "$PYVER" | tr -d '.')
  ok "rootfs python3 = $PYVER (cp$CPVER)"
  out=$($CHROOT uname -r 2>/dev/null)
  ok "chroot 可用(uname -r 回显 $out, qemu-user 下不代表目标内核)"
}

# ================= P3 装包 =================
stage_p3() {
  STAGE=P3
  log "apt 装包"
  PKGS=$(grep -v '^[[:space:]]*#' "$HERE/packages.list" | sed '/^[[:space:]]*$/d' | tr '\n' ' ')
  [ -n "$PKGS" ] || { warn "packages.list 为空"; return 0; }
  if [ "$DRY_RUN" = "1" ]; then
    printf '  [dry] 目标包: %s\n' "$PKGS"
    return 0
  fi
  missing=""
  for p in $PKGS; do
    if in_root dpkg -s "$p" 2>/dev/null | grep -qE '^Status: (install|hold) ok installed'; then :; else missing="$missing $p"; fi
  done
  if [ -z "$missing" ]; then ok "包都已在镜像内"; return 0; fi
  warn "缺包:$missing"

  log "apt-get update(尽力而为)"
  in_root env DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=20 update >/dev/null 2>&1 || warn "apt-get update 失败(容器 apt 网络受限, 继续走 print-uris)"

  rm -f "$WORK/uris.txt" "$WORK/urls.txt"
  in_root apt-get install -y --print-uris $missing > "$WORK/uris.txt" 2> "$WORK/uris.err" || warn "print-uris 返回非 0"
  sed -n "s/^'\([^']*\.deb\)'.*/\1/p" "$WORK/uris.txt" > "$WORK/urls.txt"
  n_url=$(wc -l < "$WORK/urls.txt")
  log "待下载 deb: $n_url 个"

  if [ "$n_url" -gt 0 ]; then
    run mkdir -p "$R/var/cache/apt/archives"
    while read -r u; do
      [ -n "$u" ] || continue
      f=$(basename "$u")
      if [ -s "$R/var/cache/apt/archives/$f" ]; then ok "已缓存 $f"; continue; fi
      run curl -fsSL --retry 2 --connect-timeout 15 -o "$R/var/cache/apt/archives/$f" "$u" || die "下载失败: $u"
      ok "下载 $f"
    done < "$WORK/urls.txt"

    debs=""
    for f in "$R"/var/cache/apt/archives/*.deb; do
      [ -f "$f" ] || continue
      debs="$debs /var/cache/apt/archives/$(basename "$f")"
    done
    log "dpkg --unpack"
    in_root dpkg --unpack $debs || warn "dpkg --unpack 有告警(依赖顺序无关)"
  else
    warn "print-uris 没算出 URL(apt lists 可能为空), 退回直连安装"
    in_root env DEBIAN_FRONTEND=noninteractive apt-get install -y $missing || warn "直连安装失败"
  fi

  log "dpkg --configure -a"
  in_root env DEBIAN_FRONTEND=noninteractive dpkg --configure -a || warn "首轮 configure 有告警"
  in_root env DEBIAN_FRONTEND=noninteractive dpkg --configure -a || warn "次轮 configure 有告警"

  bad=""
  for p in $PKGS; do
    if in_root dpkg -s "$p" 2>/dev/null | grep -qE '^Status: (install|hold) ok installed'; then :; else bad="$bad $p"; fi
  done
  if [ -n "$bad" ]; then
    die "仍有包未装上:$bad (查 $WORK/uris.err; deb 缓存在 $R/var/cache/apt/archives)"
  fi
  ok "全部包安装完成"
}

# ================= P4 内核模块 =================
stage_p4() {
  STAGE=P4
  log "固化内核模块($KREL)"
  MODS="esp4 ah4 esp6 ah6 authenc authencesn seqiv xcbc geniv echainiv xt_esp iptable_filter"
  run mkdir -p "$MOD_DIR"
  n=0
  n_bad=0
  for m in $MODS; do
    src=$(ls "$MOD_SRC/$m.ko" 2>/dev/null | head -n 1)
    if [ -z "$src" ]; then
      warn "缺 $m.ko($MOD_SRC)"; n_bad=$((n_bad + 1)); continue
    fi
    vm=$(modinfo -F vermagic "$src" 2>/dev/null | awk '{print $1}')
    if [ -n "$vm" ] && [ "$vm" != "$KREL" ]; then
      warn "$m.ko vermagic=$vm, 期望 $KREL"; n_bad=$((n_bad + 1)); continue
    fi
    if [ "$DRY_RUN" = "1" ]; then printf '  [dry] cp %s -> %s\n' "$src" "$MOD_DIR/$m.ko"; else cp -f "$src" "$MOD_DIR/$m.ko"; chmod 644 "$MOD_DIR/$m.ko"; fi
    n=$((n + 1))
    ok "放 $m.ko"
  done
  [ "$n" -gt 0 ] || warn "一个模块都没放(P4 依赖 MOD_SRC)"
  [ "$n_bad" = "0" ] || warn "$n_bad 个模块被跳过"

  write_root etc/modules-load.d/ipsec.conf 644 <<'EOF'
esp4
ah4
esp6
ah6
authenc
seqiv
xcbc
xt_esp
iptable_filter
EOF

  log "写 depmod 搜索顺序 etc/depmod.d/gateway.conf"
  write_root etc/depmod.d/gateway.conf 644 <<'EOF'
search extra updates ubuntu built-in
EOF

  log "depmod -a $KREL"
  dd_err=$WORK/depmod.err
  MD_FILE=$R/lib/modules/$KREL/modules.dep
  MD_BIN=$R/lib/modules/$KREL/modules.dep.bin
  dep_bin_has_extra() { [ -s "$MD_BIN" ] && grep -aq 'extra/esp4' "$MD_BIN"; }
  if in_root /sbin/depmod -a "$KREL" 2>"$dd_err"; then :; else warn "chroot depmod 返回非 0"; fi
  dd_n=$(grep -c 'extra/.*\.ko' "$MD_FILE" 2>/dev/null || true)
  [ -n "$dd_n" ] || dd_n=0
  if [ "$dd_n" = "0" ] && [ -s "$dd_err" ]; then sed -n '1,5p' "$dd_err" | sed 's/^/    /' >&2; fi
  if { [ "$dd_n" = "0" ] || ! dep_bin_has_extra; } && command -v depmod >/dev/null 2>&1; then
    warn "chroot depmod 未生成含 extra 的 .bin, 改用宿主 depmod -b 兜底"
    if depmod --help 2>&1 | grep -q -- '--config'; then
      depmod -C "$R/etc/depmod.d" -b "$R" -a "$KREL" >/dev/null 2>&1 || depmod -b "$R" -a "$KREL" >/dev/null 2>&1 || warn "宿主 depmod 返回非 0"
    else
      depmod -b "$R" -a "$KREL" >/dev/null 2>&1 || warn "宿主 depmod 返回非 0"
    fi
    dd_n=$(grep -c 'extra/.*\.ko' "$MD_FILE" 2>/dev/null || true)
    [ -n "$dd_n" ] || dd_n=0
  fi
  if [ "$dd_n" = "0" ] || ! dep_bin_has_extra; then
    warn "depmod 未把 extra 收录进 modules.dep.bin, 手工补文本索引(不删 .bin)"
    for ko in "$MOD_DIR"/*.ko; do
      [ -f "$ko" ] || continue
      grep -q "extra/$(basename "$ko"):" "$MD_FILE" 2>/dev/null || printf 'extra/%s:\n' "$(basename "$ko")" >> "$MD_FILE"
    done
    dd_n=$(grep -c 'extra/.*\.ko' "$MD_FILE" 2>/dev/null || true)
    [ -n "$dd_n" ] || dd_n=0
  fi
  if [ ! -s "$MD_BIN" ]; then
    die "modules.dep.bin 缺失或为空, kmod 无法按名字加载; 拒绝出厂"
  fi
  if [ "$dd_n" = "0" ]; then
    die "modules.dep 仍没有 extra 模块(开机 modprobe 会失败)"
  fi
  if dep_bin_has_extra; then
    ok "modules.dep.bin 收录 extra 模块($dd_n 条文本索引)"
  else
    warn "modules.dep.bin 未收录 extra, 写 $R/etc/gateway/need-depmod 由首启 provision 重建"
    if [ "$DRY_RUN" != "1" ]; then
      mkdir -p "$R/etc/gateway"
      printf 'modules.dep.bin 缺 extra 索引, provision 首启会 depmod -a\n' > "$R/etc/gateway/need-depmod"
      chmod 644 "$R/etc/gateway/need-depmod"
    fi
  fi
}

# ================= P5 strongSwan 插件 =================
stage_p5() {
  STAGE=P5
  log "固化 strongSwan 插件"
  PLUG=$R/usr/lib/ipsec/plugins
  run mkdir -p "$PLUG"
  n=0
  for so in "$PLUGIN_SO"/*.so; do
    [ -f "$so" ] || continue
    a=$(elf_arch "$so")
    if [ "$a" != "aarch64" ]; then warn "$(basename "$so") 是 $a, 板端加载不了"; continue; fi
    run cp -f "$so" "$PLUG/$(basename "$so")"
    run chmod 644 "$PLUG/$(basename "$so")"
    n=$((n + 1))
    ok "放 $(basename "$so")"
  done
  [ "$n" -gt 0 ] || warn "没放任何自编插件(PLUGIN_SO=$PLUGIN_SO)"
  if [ "$DRY_RUN" != "1" ]; then
    for want in libstrongswan-eap-aka.so libstrongswan-eap-tls.so libstrongswan-eap-radius.so libstrongswan-eap-mschapv2.so; do
      if [ -f "$PLUG/$want" ]; then ok "$want 在位"; else warn "$want 缺失(该认证方式不可用)"; fi
    done
  fi

  for c in eap-aka eap-mschapv2; do
    write_root "etc/strongswan.d/charon/$c.conf" 644 <<EOF
$c {
    load = yes
}
EOF
  done
}

# ================= P6 网关三服务 + 模型 + vendor =================
stage_p6() {
  STAGE=P6
  log "固化网关三服务"
  run mkdir -p "$R/opt/gateway/models" "$R/opt/gateway/vendor" "$R/opt/gateway/ipsec" "$R/opt/gateway/tools"
  # 必须先解包 vendor 再跑 install.sh：install.sh 镜像模式会强校验全部 vendor 依赖。
  [ -n "$PYVER" ] || PYVER=3.10
  [ -n "$CPVER" ] || CPVER=$(printf '%s' "$PYVER" | tr -d '.')
  log "解包 vendor wheel(python $PYVER, cp$CPVER)"
  if [ "$DRY_RUN" = "1" ]; then
    printf '  [dry] 解包 wheel -> %s/opt/gateway/vendor\n' "$R"
  else
    grep -v '^[[:space:]]*#' "$HERE/wheels.txt" | sed '/^[[:space:]]*$/d' > "$WORK/wheels.txt"
    command -v python3 >/dev/null 2>&1 || die "构建机缺少 python3, 无法解包 vendor wheel"
    while read -r line; do
      [ -n "$line" ] || continue
      glob=$(printf '%s' "$line" | awk '{print $1}')
      [ -n "$glob" ] || continue
      # 只有带通配符的 glob(如 rknn3 的 cp310-*) 才按镜像 Python 版本替换 CP 标签；
      # 精确文件名(如 cryptography 的 cp39-abi3)不得替换，abi3 轮子本身兼容 3.10。
      if printf '%s' "$glob" | grep -q '\*'; then
        glob=$(printf '%s' "$glob" | sed -E "s/cp3[0-9]+/cp$CPVER/")
      fi
      set -- $WHEEL_DIR/$glob
      whl=$1
      if [ ! -f "$whl" ]; then
        die "wheel 没找到: $WHEEL_DIR/$glob"
      fi
      python3 -m zipfile -e "$whl" "$R/opt/gateway/vendor" || die "解包失败: $whl"
      ok "vendor $(basename "$whl")"
    done < "$WORK/wheels.txt"
    find "$R/opt/gateway/vendor" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
    chmod -R a+rX "$R/opt/gateway/vendor"
  fi

  if [ "$DRY_RUN" = "1" ]; then
    printf '  [dry] IMAGE_ROOT=%s bash %s/install.sh\n' "$R" "$GATEWAY_DIR"
  else
    if [ -f "$GATEWAY_DIR/install.sh" ]; then
      IMAGE_ROOT=$R bash "$GATEWAY_DIR/install.sh" || die "gateway install.sh 失败"
      ok "install.sh 完成(IMAGE_ROOT 模式)"
    else
      die "找不到 $GATEWAY_DIR/install.sh"
    fi
  fi

  if [ -d "$GATEWAY_DIR/ipsec" ]; then
    for f in "$GATEWAY_DIR"/ipsec/*; do
      [ -f "$f" ] || continue
      run cp -f "$f" "$R/opt/gateway/ipsec/"
    done
    run chmod 755 "$R/opt/gateway/ipsec/install-ipsec.sh" "$R/opt/gateway/ipsec/board_p0.sh" 2>/dev/null || true
    ok "IPsec 运维脚本进 /opt/gateway/ipsec"
  fi

  n_model=0
  for f in "$MODEL_DIR"/*.rknn "$MODEL_DIR"/*.weight; do
    [ -f "$f" ] || continue
    run cp -f "$f" "$R/opt/gateway/models/"
    n_model=$((n_model + 1))
    ok "模型 $(basename "$f")"
  done
  [ "$n_model" -gt 0 ] || warn "没拷模型($MODEL_DIR)"

  for u in gateway-provision gateway-netcfg; do
    install_root_file "$GATEWAY_DIR/systemd/$u.service" "etc/systemd/system/$u.service" 644
  done
  for u in gateway-control gateway-uplink gateway-detect gateway-provision gateway-netcfg gateway-db-init gateway-web; do
    enable_unit "$u.service"
  done
}

# ================= P7 现场配置 =================
stage_p7() {
  STAGE=P7
  log "现场配置"
  [ -n "$WIFI_IF" ] || WIFI_IF=wlan0
  [ -n "$LAN_IF" ] || LAN_IF=eth0
  [ -n "$LAN_NET" ] || LAN_NET=192.168.10.0/24
  [ -n "$TZ" ] || TZ=Asia/Shanghai
  # 板 LAN 口静态地址默认 192.168.10.48: 历史默认用 .1, 与现场锐捷设备的网关 .1
  # 撞车(同段重复 IP, 接交换机时两边 ARP 互抢), 所以网关自己不再占 .1。
  [ -n "$LAN_ADDR" ] || LAN_ADDR=192.168.10.48
  LAN_PREFIX=$(printf '%s' "$LAN_NET" | cut -d/ -f2)
  LAN_CIDR=$LAN_ADDR/$LAN_PREFIX
  lan_net3=$(printf '%s' "$LAN_NET" | cut -d/ -f1 | cut -d. -f1-3)
  lan_addr3=$(printf '%s' "$LAN_ADDR" | cut -d. -f1-3)
  [ "$lan_net3" = "$lan_addr3" ] || warn "LAN_ADDR=$LAN_ADDR 不在 LAN_NET=$LAN_NET 内(请核对)"
  ok "LAN $LAN_IF $LAN_CIDR / WiFi $WIFI_IF"

  write_root etc/gateway/netcfg.conf 644 <<EOF
# 由 bake-rootfs.sh 生成; gateway-netcfg.sh 开机读它
WIFI_IF=$WIFI_IF
LAN_IF=$LAN_IF
LAN_CIDR=$LAN_CIDR
WAN_IF=$WAN_IF
EOF

  write_root etc/systemd/network/10-lan.network 644 <<EOF
[Match]
Name=$LAN_IF

[Network]
Address=$LAN_CIDR
ConfigureWithoutCarrier=yes
EOF

  write_root etc/systemd/network/20-wan-wifi.network 644 <<EOF
[Match]
Name=$WIFI_IF

[Network]
DHCP=yes
ConfigureWithoutCarrier=yes
EOF

  if [ -n "$WIFI_PSK" ]; then
    if [ -d "$R/etc/NetworkManager" ]; then
      write_root etc/NetworkManager/system-connections/gateway-wifi.nmconnection 600 <<EOF
[connection]
id=gateway-wifi
type=wifi
interface-name=$WIFI_IF
autoconnect=true

[wifi]
mode=infrastructure
ssid=$SSID

[wifi-security]
key-mgmt=wpa-psk
psk=$WIFI_PSK

[ipv4]
method=auto

[ipv6]
method=auto
EOF
      ok "NetworkManager 连接配置已写入"
      enable_unit NetworkManager.service
    fi
    write_root "etc/wpa_supplicant/wpa_supplicant-$WIFI_IF.conf" 600 <<EOF
ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev
update_config=1
country=CN

network={
    ssid="$SSID"
    psk="$WIFI_PSK"
    key_mgmt=WPA-PSK
}
EOF
    enable_unit "wpa_supplicant@$WIFI_IF.service"
  else
    warn "WIFI_PSK 为空: 不预置 WiFi, 开机需手工 nmcli/wpa_cli 连一次"
  fi
  enable_unit systemd-networkd.service

  if [ -f "$R/usr/share/zoneinfo/$TZ" ]; then
    if [ "$DRY_RUN" = "1" ]; then printf '  [dry] 时区 -> %s\n' "$TZ"; else
      backup_file etc/localtime
      rm -f "$R/etc/localtime"
      ln -s "/usr/share/zoneinfo/$TZ" "$R/etc/localtime"
      printf '%s\n' "$TZ" > "$R/etc/timezone"
    fi
    ok "时区 $TZ"
  else
    warn "找不到时区文件 /usr/share/zoneinfo/$TZ"
  fi

  if [ -n "$ALSA_STATE" ] && [ -f "$ALSA_STATE" ]; then
    run mkdir -p "$R/var/lib/alsa"
    install_root_file "$ALSA_STATE" var/lib/alsa/asound.state 644
  else
    warn "没给 ALSA_STATE, 音量档位不固化(开机跑一次 amixer 五档即可)"
  fi

  write_root etc/sysctl.d/61-gateway.conf 644 <<'EOF'
# 网关转发(与 IPsec 的 60-ipsec.conf 互补)
net.ipv4.ip_forward = 1
net.ipv4.conf.all.forwarding = 1
EOF
  if [ -f "$GATEWAY_DIR/ipsec/sysctl-ipsec.conf" ]; then
    install_root_file "$GATEWAY_DIR/ipsec/sysctl-ipsec.conf" etc/sysctl.d/60-ipsec.conf 644
  fi

  # 隧道对端网段与远程接入地址池(与 install-ipsec.sh 的默认值保持一致;
  # 池必须落在 remote_ts 里, 否则拿到虚拟 IP 的客户端回程包不匹配 in 策略)
  [ -n "$REMOTE_NET" ] || REMOTE_NET=192.168.20.0/24
  [ -n "$POOL_CIDR" ] || POOL_CIDR=10.98.0.0/24

  WAN_FOR_NAT=$WIFI_IF
  [ -n "$WAN_IF" ] && WAN_FOR_NAT=$WAN_IF
  write_root etc/iptables/rules.v4 640 <<EOF
*nat
:PREROUTING ACCEPT [0:0]
:INPUT ACCEPT [0:0]
:OUTPUT ACCEPT [0:0]
:POSTROUTING ACCEPT [0:0]
-A POSTROUTING -s $LAN_NET -d $REMOTE_NET -j RETURN
-A POSTROUTING -s $LAN_NET -d $POOL_CIDR -j RETURN
-A POSTROUTING -o $WAN_FOR_NAT -j MASQUERADE
COMMIT
*filter
:INPUT ACCEPT [0:0]
:FORWARD DROP [0:0]
:OUTPUT ACCEPT [0:0]
-A FORWARD -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
-A FORWARD -i $LAN_IF -o $WAN_FOR_NAT -j ACCEPT
-A FORWARD -i $WAN_FOR_NAT -o $LAN_IF -j ACCEPT
-A FORWARD -i $LAN_IF -o $LAN_IF -j ACCEPT
COMMIT
EOF
  enable_unit netfilter-persistent.service

  # 出厂卫生: 只保留 swanctl 路径(charon-systemd), 关掉 legacy starter
  run rm -f "$R/etc/systemd/system/multi-user.target.wants/strongswan-starter.service"

  # iptables 后端统一到 legacy: rules.v4 是 legacy 语法, 若默认走 nft 后端,
  # netfilter-persistent 恢复的规则与运行时看到的不是同一套(表现为重启后规则丢失)
  for alt in iptables ip6tables; do
    if [ -x "$R/usr/sbin/$alt-legacy" ] || [ -x "$R/sbin/$alt-legacy" ]; then
      if [ "$DRY_RUN" = "1" ]; then
        echo "  [dry] update-alternatives --set $alt /usr/sbin/$alt-legacy"
      else
        in_root update-alternatives --set "$alt" "/usr/sbin/$alt-legacy" >/dev/null 2>&1 \
          && ok "alternatives: $alt -> $alt-legacy" \
          || warn "update-alternatives 设置 $alt-legacy 失败(重启后规则可能不生效)"
      fi
    else
      warn "镜像里没有 $alt-legacy(iptables 包版本?)"
    fi
  done

  write_root etc/mosquitto/conf.d/gateway.conf 644 <<'EOF'
# 网关本机 broker: 只服务板内三服务与隧道内运维
listener 1883 0.0.0.0
allow_anonymous true
persistence true
# 这里不能再写持久化目录: /etc/mosquitto/mosquitto.conf 已有同一项,
# 两处重复会让 mosquitto 启动即退出(Error: Duplicate persistence_location)
EOF
  enable_unit mosquitto.service

  # 出厂调试 SSH: 旧镜像靠现场手工改 sshd_config 才能用 root 口令登录;
  # 新镜像必须自带 drop-in, 否则首启只有串口/ADB 可用。
  write_root etc/ssh/sshd_config.d/99-gateway.conf 644 <<'EOF'
# 出厂镜像: 允许现场调试账号 root 使用口令 SSH（生产可在首检后改回）
PermitRootLogin yes
PasswordAuthentication yes
EOF
  write_root etc/tmpfiles.d/sshd.conf 644 <<'EOF'
d /run/sshd 0755 root root -
EOF
  if [ "$DRY_RUN" != "1" ]; then
    if ! grep -q '^Include /etc/ssh/sshd_config.d/\*\.conf' "$R/etc/ssh/sshd_config" 2>/dev/null; then
      backup_file etc/ssh/sshd_config
      printf '\nInclude /etc/ssh/sshd_config.d/*.conf\n' >> "$R/etc/ssh/sshd_config"
      ok "sshd_config 追加 Include sshd_config.d"
    fi
  fi

  write_root etc/dconf/profile/user 644 <<'EOF'
user-db:user
system-db:local
EOF
  write_root etc/dconf/db/local.d/00-gateway 644 <<'EOF'
# 工业现场: 不许自动关屏/休眠
[org/gnome/desktop/session]
idle-delay=uint32 0

[org/gnome/settings-daemon/plugins/power]
sleep-inactive-ac-type='nothing'
EOF

  # 现场只用网关自带 OTA；隐藏 Ubuntu 桌面的“待更新”气泡，关闭登录 MOTD/发行版提示。
  # apt-daily* 定时器和安全源保留，系统包仍可手工 apt 更新。
  if [ "$DRY_RUN" = "1" ]; then
    printf '  [dry] 关闭 Ubuntu 桌面/登录更新提示\n'
  else
    for rel in etc/xdg/autostart/update-notifier.desktop etc/xdg/autostart/ubuntu-advantage-notification.desktop; do
      [ -f "$R/$rel" ] || continue
      backup_file "$rel"
      sed -i '/^Hidden=/d; /^X-GNOME-Autostart-enabled=/d' "$R/$rel"
      printf '\nHidden=true\nX-GNOME-Autostart-enabled=false\n' >> "$R/$rel"
      chmod 644 "$R/$rel"
    done
    if [ -f "$R/etc/update-manager/release-upgrades" ]; then
      backup_file etc/update-manager/release-upgrades
      if grep -q '^Prompt=' "$R/etc/update-manager/release-upgrades"; then
        sed -i 's/^Prompt=.*/Prompt=never/' "$R/etc/update-manager/release-upgrades"
      else
        printf '\nPrompt=never\n' >> "$R/etc/update-manager/release-upgrades"
      fi
    else
      mkdir -p "$R/etc/update-manager"
      printf '[DEFAULT]\nPrompt=never\n' > "$R/etc/update-manager/release-upgrades"
      chmod 644 "$R/etc/update-manager/release-upgrades"
    fi
    for motd in 50-motd-news 90-updates-available 91-contract-ua-esm-status 91-release-upgrade; do
      [ -f "$R/etc/update-motd.d/$motd" ] && chmod -x "$R/etc/update-motd.d/$motd"
    done
    for timer in update-notifier-motd.timer motd-news.timer update-notifier-download.timer; do
      want="$R/etc/systemd/system/timers.target.wants/$timer"
      if [ -L "$want" ]; then
        backup_file "etc/systemd/system/timers.target.wants/$timer"
        rm -f "$want"
      fi
      ln -sf /dev/null "$R/etc/systemd/system/$timer"
      printf 'rm -f "%s/etc/systemd/system/%s"\n' "$R" "$timer" >> "$BK/restore.sh"
    done
    ok "已关闭 Ubuntu 桌面/登录更新提示（autostart 隐藏、Prompt=never、MOTD 去执行位、通知 timer mask）"
  fi

  IMG_VERSION=$IMAGE_VERSION_ENV-$(date +%Y%m%d)
  DISTRO=$(sed -n 's/^VERSION_ID=//p' "$R/etc/os-release" | tr -d '"' | head -n 1)
  # Oracle MySQL 输出 "mysql  Ver 8.0.46-0ubuntu0.22.04.6 ..."，旧 sed 只认 MariaDB 的 Distrib
  MYSQL_VER=$(in_root mysql --version 2>/dev/null | sed -n 's/.*Ver \([0-9][0-9.]*\).*/\1/p' | head -n 1)
  [ -n "$MYSQL_VER" ] || MYSQL_VER=unknown
  write_root etc/gateway/image-release 644 <<EOF
# 由 bake-rootfs.sh 生成; 板的"出厂身份证"
image_version=$IMG_VERSION
image_built_at=$(date '+%Y-%m-%dT%H:%M:%S%z')
gateway_version=$GATEWAY_VER
ipsec_version=$IPSEC_VER
kernel_release=$KREL
distro=$DISTRO
serial=baked
model=ATK-DLRK3588
mysql_version=$MYSQL_VER
EOF
  # OTA 基线版本：与 image-release.gateway_version 同一来源，但 OTA 模块只读此文件
  write_root opt/gateway/VERSION 644 <<EOF
$IMAGE_VERSION_ENV
EOF
  ok "image-release $IMG_VERSION (mysql $MYSQL_VER)"
}

# ================= P8 provision + netcfg =================
stage_p8() {
  STAGE=P8
  log "首启配给与网络收尾"
  install_root_file "$HERE/provision.sh" usr/local/sbin/gateway-provision.sh 755
  install_root_file "$HERE/netcfg.sh" usr/local/sbin/gateway-netcfg.sh 755
  for u in gateway-provision gateway-netcfg; do
    install_root_file "$GATEWAY_DIR/systemd/$u.service" "etc/systemd/system/$u.service" 644
    enable_unit "$u.service"
  done
  if [ "$DRY_RUN" != "1" ]; then
    head -n 1 "$R/usr/local/sbin/gateway-provision.sh" | grep -q '/bin/sh' || warn "provision.sh shebang 异常"
    ok "provision/netcfg 就位"
  fi
}

# ================= P9 清理 + 体检 =================
stage_p9() {
  STAGE=P9
  log "清理与体检"
  # proot 下 apt postinst 初始化 MySQL 数据目录时, 文件可能落成 root:root,
  # 真机 mysql 用户无法写 binlog/redo, 首启报 errno 13。打包前统一修正属主。
  if [ -d "$R/var/lib/mysql" ]; then
    # 宿主机可能没有 mysql 用户，必须用 rootfs 里的数字 uid/gid（110/112 因镜像而异）
    MYSQL_UID=$(awk -F: '$1=="mysql" {print $3}' "$R/etc/passwd")
    MYSQL_GID=$(awk -F: '$1=="mysql" {print $3}' "$R/etc/group")
    if [ -n "$MYSQL_UID" ] && [ -n "$MYSQL_GID" ]; then
      run chown -R "$MYSQL_UID:$MYSQL_GID" "$R/var/lib/mysql"
      ok "MySQL 数据目录属主 mysql($MYSQL_UID:$MYSQL_GID)"
    else
      die "rootfs 缺少 mysql 用户/组, 无法修正 /var/lib/mysql 属主"
    fi
  fi
  if [ -d "$R/var/log/mysql" ]; then
    ADM_GID=$(awk -F: '$1=="adm" {print $3}' "$R/etc/group")
    MYSQL_UID=$(awk -F: '$1=="mysql" {print $3}' "$R/etc/passwd")
    if [ -n "$ADM_GID" ] && [ -n "$MYSQL_UID" ]; then
      run chown -R "$MYSQL_UID:$ADM_GID" "$R/var/log/mysql"
    fi
  fi
  # dconf 的 local.d 源文件必须在出厂镜像里编译成 /etc/dconf/db/local；
  # 否则首启 gnome idle-delay 退回默认 300s，P0 C14 的 dconf.compiled/gnome.idle0 会失败。
  if [ -f "$R/etc/dconf/db/local.d/00-gateway" ] || [ -f "$R/etc/dconf/db/local.d/00-gateway-hmi" ]; then
    if in_root dconf update; then
      ok "dconf 数据库已编译"
    else
      die "dconf update 失败"
    fi
  else
    die "rootfs 缺少 dconf local.d 源文件"
  fi
  run rm -f "$R/usr/bin/qemu-aarch64-static"
  run rm -f "$R/usr/sbin/policy-rc.d"
  # 私钥/psk 由 provision 首启生成; 镜像里带了就是泄露(manifest refuse_if_present 会拦, preflight 直接 FAIL)
  run rm -rf "$R/etc/swanctl/private"
  run rm -f "$R/etc/swanctl/psk.txt"
  # 清掉 bake 中间备份(当前镜像带了 3 次备份共 101 条), 不让它进出厂镜像
  run rm -rf "$R/.bake-backup"
  if [ "$DRY_RUN" != "1" ]; then
    rm -f "$R"/var/cache/apt/archives/*.deb
    ok "清掉 apt 缓存 deb"
  fi
  if [ "$DRY_RUN" = "1" ]; then
    printf '  [dry] bash %s/preflight.sh --root %s\n' "$HERE" "$R"
    return 0
  fi
  bash "$HERE/preflight.sh" --root "$R" --manifest "$HERE/manifest.json" || die "preflight 有 FAIL, 不打包"
  ok "preflight 全绿"
}

# ================= PACK 打镜像 =================
stage_pack() {
  STAGE=PACK
  log "打镜像"
  if [ "$DO_PACK" != "1" ]; then
    warn "DO_PACK=$DO_PACK, 跳过打包(手动: cd $SDK/ubuntu && ./mk-image.sh; cd $SDK && ./build.sh updateimg)"
    return 0
  fi
  OLD=$SDK/output/firmware/update.img
  if [ -f "$OLD" ]; then
    run cp -a "$OLD" "$OLD.bak-$STAMP"
    ok "旧镜像备份 $OLD.bak-$STAMP"
  else
    warn "没有旧 update.img 可备份(首次打包)"
  fi
  log "mk-image.sh(在 $SDK/ubuntu 下跑)"
  run bash -c "cd '$SDK/ubuntu' && ./mk-image.sh" || die "mk-image.sh 失败"
  log "build.sh updateimg"
  run bash -c "cd '$SDK' && ./build.sh updateimg" || die "build.sh updateimg 失败"
  if [ -f "$OLD" ] && [ "$DRY_RUN" != "1" ]; then
    OLD_REAL=$(readlink -f "$OLD" 2>/dev/null || printf '%s' "$OLD")
    sz=$(stat -Lc %s "$OLD" 2>/dev/null || wc -c < "$OLD")
    sum=$(sha256sum "$OLD" | awk '{print $1}')
    ok "新镜像 $OLD_REAL"
    printf '       体积 %s 字节\n       sha256 %s\n' "$sz" "$sum"
    printf '       烧写: RKDevTool 加载 update.img -> 升级固件\n'
  fi
}

# ---------------- 主流程 ----------------
if [ "$CHECK_ONLY" = "1" ]; then
  bash "$HERE/preflight.sh" --root "$R" --manifest "$HERE/manifest.json"
  exit $?
fi

if [ "$DRY_RUN" != "1" ] && [ "$(id -u)" != "0" ]; then
  die "必须以 root 跑(proot + 写 rootfs)"
fi

init_backup
ok "rootfs=$R  backup=$BK"

if [ -n "$STAGES_ARG" ]; then
  STAGES=$(printf '%s' "$STAGES_ARG" | tr ',' ' ')
else
  STAGES="P0 P1 P2 P3 P4 P5 P6 P7 P8 P9 PACK"
fi

for st in $STAGES; do
  case "$st" in
    P0) stage_p0 ;;
    P1) stage_p1 ;;
    P2) stage_p2 ;;
    P3) stage_p3 ;;
    P4) stage_p4 ;;
    P5) stage_p5 ;;
    P6) stage_p6 ;;
    P7) stage_p7 ;;
    P8) stage_p8 ;;
    P9) stage_p9 ;;
    PACK|P10) stage_pack ;;
    *) die "未知阶段 $st (可选 P0..P9,PACK)" ;;
  esac
done

STAGE=done
log "全部完成"
if [ -d "$BK" ]; then
  printf '\n  回滚: sudo bash %s --env %s --rollback=%s\n' "$0" "$ENV_FILE" "$STAMP"
  printf '  备份: %s\n' "$BK"
else
  printf '\n  回滚: 本次全量 bake 已跑 P9, rootfs 内备份已清理, 不能 --rollback; 需从干净 rootfs 重烤\n'
fi
printf '  板端验收: sudo bash /opt/gateway/ipsec/board_p0.sh\n'
