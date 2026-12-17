#!/bin/bash
# ============================================================
# RK3588 智能网关 —— 一键安装 / 升级
# 两种模式:
#   现场模式(默认):  sudo bash install.sh        装进运行中的板子(/opt /etc /var)
#   镜像模式:         sudo IMAGE_ROOT=/path/binary bash install.sh
#                    把文件铺进 rootfs 树, 不跑 pip、不跑 systemctl(pip 依赖走
#                    bake-rootfs.sh 解包的 /opt/gateway/vendor)
# 重复执行安全: 只覆盖程序, 不删配置和数据
# ============================================================
set -e

SRC_DIR=$(cd "$(dirname "$0")" && pwd)
PIP_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple
MODE=live
TARGET=""
if [ -n "$IMAGE_ROOT" ]; then
  MODE=image
  if [ ! -d "$IMAGE_ROOT" ]; then
    echo "IMAGE_ROOT 不存在: $IMAGE_ROOT" >&2
    exit 2
  fi
  TARGET=$(cd "$IMAGE_ROOT" && pwd)
  echo "== 镜像模式: 目标 rootfs 树 $TARGET =="
else
  if [ "$(id -u)" != "0" ]; then
    echo "现场模式需要 root: sudo bash $0" >&2
    exit 2
  fi
  echo "== 现场模式: 目标本机 / =="
fi

P=$TARGET/opt/gateway
E=$TARGET/etc/gateway
V=$TARGET/var/lib/gateway
U=$TARGET/etc/systemd/system
W=$U/multi-user.target.wants

mkdir -p "$P" "$P/models" "$P/vendor" "$P/systemd" "$E"
mkdir -p "$V/inbox" "$V/processed" "$V/out" "$V/spool"
mkdir -p "$TARGET/var/log/gateway" "$E/backups"
chmod 700 "$V/inbox" "$V/spool" "$E/backups"
echo "[1/6] 目录 OK ($MODE)"

# ---- [2/6] 程序 ----
for f in "$SRC_DIR"/*.py; do
  [ -f "$f" ] || continue
  cp -f "$f" "$P/"
done
# Web 控制台与板端 HMI 是包目录，必须整目录复制（顶层 *.py 循环覆盖不到）。
for d in webui board_ui; do
  if [ -d "$SRC_DIR/$d" ]; then
    rm -rf "$P/$d"
    cp -a "$SRC_DIR/$d" "$P/$d"
    find "$P/$d" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
  else
    echo "    [WARN] 缺 $SRC_DIR/$d" >&2
  fi
done
# 源文件可能来自 Windows 打包(666)，安装后统一为 644，避免预检权限告警
find "$P" -type f \( -name '*.py' -o -name '*.html' -o -name '*.js' -o -name '*.css' -o -name '*.json' \) -exec chmod 644 {} + 2>/dev/null || true
for f in schema.sql db-init.sh; do
  if [ -f "$SRC_DIR/$f" ]; then
    cp -f "$SRC_DIR/$f" "$P/"
  else
    echo "    [WARN] 缺 $SRC_DIR/$f (MySQL 初始化会失败)" >&2
  fi
done
chmod 755 "$P/db-init.sh" 2>/dev/null || true
# 板端 HMI 启动器 + 图形会话自启
mkdir -p "$TARGET/usr/local/bin"
if [ -f "$SRC_DIR/bin/gateway-hmi" ]; then
  cp -f "$SRC_DIR/bin/gateway-hmi" "$TARGET/usr/local/bin/gateway-hmi"
  chmod 755 "$TARGET/usr/local/bin/gateway-hmi"
fi
if [ -d "$TARGET/home/alientek" ] && [ -f "$SRC_DIR/image/gateway-hmi.desktop" ]; then
  mkdir -p "$TARGET/home/alientek/.config/autostart"
  cp -f "$SRC_DIR/image/gateway-hmi.desktop" \
        "$TARGET/home/alientek/.config/autostart/gateway-hmi.desktop"
  chown 1000:1000 "$TARGET/home/alientek/.config/autostart/gateway-hmi.desktop" 2>/dev/null || true
fi
# 背光写权限（alientek 属 video 组）+ 关闭 GNOME 空闲熄屏（HMI 自己负责息屏/唤醒）
mkdir -p "$TARGET/etc/udev/rules.d" "$TARGET/etc/dconf/db/local.d"
if [ -f "$SRC_DIR/image/99-gateway-backlight.rules" ]; then
  cp -f "$SRC_DIR/image/99-gateway-backlight.rules" \
        "$TARGET/etc/udev/rules.d/99-gateway-backlight.rules"
  chmod 644 "$TARGET/etc/udev/rules.d/99-gateway-backlight.rules"
fi
if [ -f "$SRC_DIR/image/00-gateway-hmi" ]; then
  cp -f "$SRC_DIR/image/00-gateway-hmi" \
        "$TARGET/etc/dconf/db/local.d/00-gateway-hmi"
  chmod 644 "$TARGET/etc/dconf/db/local.d/00-gateway-hmi"
fi
# MySQL 调优文件: 只覆盖网关自己的 zz-gateway.cnf, 不碰系统其它配置
if [ -f "$SRC_DIR/image/mysql-zz-gateway.cnf" ]; then
  mkdir -p "$TARGET/etc/mysql/mysql.conf.d"
  cp -f "$SRC_DIR/image/mysql-zz-gateway.cnf" "$TARGET/etc/mysql/mysql.conf.d/zz-gateway.cnf"
fi
if [ -f "$SRC_DIR/config.yaml" ]; then
  if [ -e "$E/config.yaml" ] && [ "$MODE" = "live" ]; then
    echo "    已有 /etc/gateway/config.yaml, 不覆盖(改配置请直接编辑)"
  else
    cp -f "$SRC_DIR/config.yaml" "$E/config.yaml"
  fi
fi
# OTA 验签公钥：出厂镜像与现场安装都固化到 /etc/gateway/ota（公钥，不是私钥）
mkdir -p "$E/ota"
if [ -f "$SRC_DIR/image/ota-pub.pem" ]; then
  cp -f "$SRC_DIR/image/ota-pub.pem" "$E/ota/ota-pub.pem"
  chmod 644 "$E/ota/ota-pub.pem"
else
  echo "    [WARN] 缺 image/ota-pub.pem，OTA 升级将不可用" >&2
fi
for f in "$P"/*.py; do
  if head -n 1 "$f" | grep -q $'\r'; then
    echo "    [WARN] $(basename "$f") 含 CRLF, 板上会报 command not found" >&2
  fi
done
echo "[2/6] 程序 OK ($(ls "$P"/*.py | wc -l) 个 .py)"

# ---- [3/6] 依赖 ----
if [ "$MODE" = "image" ]; then
  echo "[3/6] 依赖检查(镜像模式: 不跑 pip, 校验 vendor)"
  miss=0
  for m in pymodbus paho rknn3lite asyncua aiosqlite anyio exceptiongroup idna \
           typing_extensions.py cryptography cffi pycparser dateutil six.py \
           pytz sortedcontainers wait_for2; do
    if [ -e "$P/vendor/$m" ]; then
      echo "    OK  vendor/$m"
    else
      echo "    [FAIL] vendor 缺 $m(pip 依赖未解包)" >&2
      miss=$((miss + 1))
    fi
  done
  if [ "$miss" -gt 0 ]; then
    echo "    [FAIL] 镜像模式缺少 $miss 项 vendor 依赖，拒绝继续" >&2
    exit 1
  fi
  if [ ! -d "$P/vendor/yaml" ] && [ ! -d "$P/vendor/PyYAML" ]; then
    echo "    [WARN] vendor 缺 yaml(python3-yaml 走 apt 装, 应已在镜像里)" >&2
  fi
  if [ ! -d "$TARGET/usr/lib/python3/dist-packages/pymysql" ] && [ ! -d "$TARGET/usr/lib/python3/dist-packages/PyMySQL" ]; then
    echo "    [WARN] 镜像缺 pymysql(python3-pymysql), MySQL 业务库会降级 disabled" >&2
  fi
  if ! grep -qs '^Package: mysql-server$' "$TARGET/var/lib/dpkg/status"; then
    echo "    [WARN] 镜像缺 mysql-server, 业务库不可用" >&2
  fi
  echo "[3/6] vendor 检查完(缺 $miss 项)"
else
  echo "[3/6] 检查 Python 依赖(缺了才装)"
  export PYTHONPATH="$P/vendor"
  # apt 缓存可能过期（现场常见 404）：失败后 update 再试一次
  apt_install() {
    DEBIAN_FRONTEND=noninteractive apt-get install -y "$@" && return 0
    echo "    apt 安装失败，尝试 apt-get update 后重试" >&2
    apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y "$@"
  }
  python3 -c "import yaml" 2>/dev/null || pip3 install -i "$PIP_MIRROR" pyyaml
  python3 -c "import paho.mqtt.client" 2>/dev/null || pip3 install -i "$PIP_MIRROR" paho-mqtt
  python3 -c "import pymodbus" 2>/dev/null || pip3 install -i "$PIP_MIRROR" "pymodbus==2.5.3"
  python3 -c "import asyncua, aiosqlite, anyio, cryptography, dateutil, pytz, sortedcontainers, wait_for2, cffi, typing_extensions" 2>/dev/null \
    || pip3 install -i "$PIP_MIRROR" "asyncua==2.1.0" "aiosqlite==0.22.1" "anyio==4.16.0" \
         "exceptiongroup==1.3.1" "idna==3.11" "typing_extensions==4.16.0" \
         "cryptography==51.0.1" "cffi==2.1.1" "pycparser==2.22" \
         "python-dateutil==2.9.0.post0" "six==1.17.0" "pytz==2026.6" \
         "sortedcontainers==2.4.0" "wait_for2==0.4.1"
  python3 -c "import cv2" 2>/dev/null || apt_install --no-install-recommends python3-opencv
  command -v v4l2-ctl >/dev/null || apt_install --no-install-recommends v4l-utils
  if ! python3 -c "import pymysql" 2>/dev/null; then
    apt_install python3-pymysql python3-cryptography \
      || pip3 install -i "$PIP_MIRROR" PyMySQL
  fi
  if ! command -v mysqld >/dev/null 2>&1; then
    echo "    安装 mysql-server(业务库)"
    apt_install --no-install-recommends mysql-server \
      || echo "    [WARN] mysql-server 安装失败, 业务库保持 disabled" >&2
  fi
  echo "[3/6] 依赖 OK"
fi

# ---- [4/6] 语法自检 ----
echo "[4/6] 语法自检"
PYBIN=python3
if [ -x "$TARGET/usr/bin/python3" ] && [ -z "$IMAGE_ROOT" ]; then PYBIN=$TARGET/usr/bin/python3; fi
for f in common.py detector.py control_service.py uplink_service.py detect_service.py camera.py modbus_sim.py \
         mqtt_ingest_service.py rules.py modbus_map.py db.py dbwriter.py auth.py api_registry.py maintenance.py \
         hmi_pin.py health_monitor.py notifier.py network_rollback.py modbus_slave_service.py \
         mqtt_cmd.py mqtt_cmd_service.py opcua_server.py watchdog.py log_rotate.py; do
  if [ ! -f "$P/$f" ]; then echo "    缺 $f" >&2; exit 1; fi
  TMPF=$P/.check-$f.py
  cp -f "$P/$f" "$TMPF"
  if ! $PYBIN -m py_compile "$TMPF"; then
    rm -f "$TMPF"
    echo "    [FAIL] $f 语法错误" >&2
    exit 1
  fi
  rm -f "$TMPF"
  echo "    OK  $f"
done
find "$P" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
for f in "$P/webui/app.py" "$P/webui/handlers.py" "$P/webui/config_schema.py" "$P/webui/vpn_apply.py" \
         "$P/webui/vpn_switch.py" "$P/webui/vpn_certs.py" "$P/webui/security_apply.py" "$P/webui/network_apply.py" "$P/webui/diagnostics.py" "$P/webui/fleet.py" "$P/webui/ota.py" \
         "$P/ota_finish.py" "$P/webui/metrics.py" "$P/webui/services.py" "$P/board_ui/main.py" "$P/board_ui/api_client.py" \
         "$P/board_ui/screen_power.py"; do
  if [ ! -f "$f" ]; then echo "    缺 $f" >&2; exit 1; fi
  if ! $PYBIN -m py_compile "$f"; then
    echo "    [FAIL] $f 语法错误" >&2
    exit 1
  fi
done
find "$P" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

# ---- [3b/6] 中文字体 / 自动登录 / HMI 自启 ----
echo "[3b/6] 中文字体与图形会话"
if [ "$MODE" = "live" ]; then
  if command -v fc-list >/dev/null 2>&1 && [ -z "$(fc-list :lang=zh 2>/dev/null)" ]; then
    echo "    安装 fonts-wqy-zenhei（HMI 中文不能出方框）"
    apt_install fonts-wqy-zenhei || echo "    [WARN] 字体安装失败，HMI 中文可能显示方框" >&2
  fi
fi
GDM_CONF=$TARGET/etc/gdm3/custom.conf
if [ -f "$GDM_CONF" ]; then
  python3 - "$GDM_CONF" <<'PYGDM'
import os, sys
path = sys.argv[1]
try:
    with open(path, "r", encoding="utf-8") as fh:
        lines = fh.read().splitlines()
except OSError:
    sys.exit(0)
out, in_daemon, done = [], False, False
for line in lines:
    stripped = line.strip()
    if stripped.startswith("["):
        if in_daemon and not done:
            out.extend(["AutomaticLoginEnable=True", "AutomaticLogin=alientek"])
            done = True
        in_daemon = stripped == "[daemon]"
    if in_daemon and (stripped.startswith("AutomaticLoginEnable") or
                      stripped.startswith("AutomaticLogin") or
                      stripped.startswith("#AutomaticLogin") or
                      stripped.startswith("# AutomaticLogin")):
        continue
    out.append(line)
if in_daemon and not done:
    out.extend(["AutomaticLoginEnable=True", "AutomaticLogin=alientek"])
    done = True
if not done:
    out = ["[daemon]", "AutomaticLoginEnable=True", "AutomaticLogin=alientek", ""] + out
with open(path, "w", encoding="utf-8") as fh:
    fh.write("\n".join(out) + "\n")
PYGDM
  echo "    GDM 自动登录: alientek"
else
  echo "    [WARN] 没找到 $GDM_CONF，跳过自动登录配置" >&2
fi

# 背光权限 + GNOME 空闲：镜像模式只铺文件，现场模式立即生效
if [ "$MODE" = "live" ]; then
  for f in /sys/class/backlight/*/brightness; do
    [ -e "$f" ] || continue
    chgrp video "$f" 2>/dev/null || true
    chmod 0664 "$f" 2>/dev/null || true
  done
  if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules >/dev/null 2>&1 || true
    udevadm trigger --subsystem-match=backlight >/dev/null 2>&1 || true
  fi
  if command -v dconf >/dev/null 2>&1; then
    dconf update >/dev/null 2>&1 || echo "    [WARN] dconf update 失败" >&2
  fi
  if [ -S /run/user/1000/bus ] && command -v gsettings >/dev/null 2>&1 \
     && id -u alientek >/dev/null 2>&1; then
    sudo -u alientek env XDG_RUNTIME_DIR=/run/user/1000 \
      DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \
      gsettings set org.gnome.desktop.session idle-delay 0 2>/dev/null \
      || echo "    [WARN] gsettings idle-delay 未生效（注销重登后生效）" >&2
    sudo -u alientek env XDG_RUNTIME_DIR=/run/user/1000 \
      DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \
      gsettings set org.gnome.settings-daemon.plugins.power idle-dim false 2>/dev/null \
      || echo "    [WARN] gsettings idle-dim 未生效（注销重登后生效）" >&2
  fi
  echo "    背光 udev 规则 + dconf（idle-delay=0）已应用"
fi

# ---- [5/6] systemd ----
echo "[5/6] 注册 systemd 服务"
if [ -d "$SRC_DIR/systemd" ]; then
  for f in "$SRC_DIR"/systemd/*.service "$SRC_DIR"/systemd/*.timer; do
    [ -f "$f" ] || continue
    cp -f "$f" "$U/"
  done
fi
mkdir -p "$W" "$U/timers.target.wants"
for u in gateway-control gateway-uplink gateway-detect gateway-mqtt-ingest gateway-provision gateway-netcfg gateway-db-init gateway-web gateway-health gateway-modbus-slave gateway-opcua gateway-mqtt-cmd gateway-logrotate gateway-backup; do
  svc=$u.service
  if [ ! -f "$U/$svc" ] && [ ! -f "$TARGET/lib/systemd/system/$svc" ] && [ ! -f "$TARGET/usr/lib/systemd/system/$svc" ]; then
    echo "    [skip] 没有 $svc"
    continue
  fi
  if [ "$MODE" = "image" ]; then
    mkdir -p "$W"
    ln -sf "/etc/systemd/system/$svc" "$W/$svc"
    echo "    enable $svc (软链)"
  else
    systemctl enable "$svc"
  fi
done
for t in gateway-db-maintenance gateway-db-backup gateway-watchdog gateway-logrotate gateway-backup; do
  tim=$t.timer
  if [ ! -f "$U/$tim" ]; then
    echo "    [skip] 没有 $tim"
    continue
  fi
  if [ "$MODE" = "image" ]; then
    ln -sf "/etc/systemd/system/$tim" "$U/timers.target.wants/$tim"
    echo "    enable $tim (软链)"
  else
    systemctl enable "$tim"
  fi
done
if [ -f "$P/image/journald-gateway.conf" ]; then
  mkdir -p "$TARGET/etc/systemd/journald.conf.d"
  cp -f "$P/image/journald-gateway.conf" "$TARGET/etc/systemd/journald.conf.d/50-gateway.conf"
  echo "    安装 journald 上限（256M/14 天）"
fi
if [ "$MODE" = "live" ]; then
  systemctl restart systemd-journald 2>/dev/null || echo "    [WARN] journald 未重启，上限下次启动生效" >&2
  systemctl daemon-reload
else
  echo "    镜像模式不跑 systemctl, 由板子首次开机的 systemd 处理"
fi

# ---- 业务库初始化(仅现场模式; 镜像模式由 gateway-db-init.service 首启执行) ----
if [ "$MODE" = "live" ] && [ -f "$P/db-init.sh" ]; then
  echo "[5b/6] 初始化 MySQL 业务库"
  if bash "$P/db-init.sh"; then
    echo "    OK 业务库就绪"
  else
    echo "    [WARN] db-init 失败: 采集/上云仍可用(DB 降级), 排查看 journalctl -u mysql / bash $P/db-init.sh" >&2
  fi
fi

# ---- [6/6] 提示 ----
echo "[6/6] 完成 ($MODE 模式)"
if [ "$MODE" = "image" ]; then
  echo "    程序: $P  配置: $E  数据: $V"
  echo "    下一步(构建机): bash preflight.sh --root $TARGET --manifest manifest.json"
else
  echo "    1) 放模型: cp *.rknn *.weight /opt/gateway/models/"
  echo "    2) 改配置: nano /etc/gateway/config.yaml   (modbus / mqtt / detect / vpn)"
  echo "    3) 启动:   systemctl start gateway-control gateway-uplink gateway-detect"
  echo "    4) 看日志: journalctl -u gateway-control -f"
  echo "    5) 首启配给: systemctl start gateway-provision (生成 device.json / api_token)"
  echo "    6) 初始口令: sudo cat /etc/gateway/initial-admin.txt (登录后删除)"
  echo "    7) 业务库: systemctl status gateway-db-init mysql"
  echo "    8) Web 控制台: http://192.168.10.48:8080 (systemctl status gateway-web)"
  echo "    9) 板端 HMI: 由 alientek 桌面自动拉起；手动: sudo -u alientek /usr/local/bin/gateway-hmi"
fi
