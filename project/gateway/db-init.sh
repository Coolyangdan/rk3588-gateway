#!/bin/bash
# ============================================================
# RK3588 智能网关 —— MySQL 业务库初始化（幂等）
#   由 gateway-db-init.service 每次开机调用, 也可手工:
#     sudo bash /opt/gateway/db-init.sh
# 做的事:
#   1. 生成 /etc/gateway/mysql.env（0600, 只生成一次）
#   2. 确保 mysqld 在跑; 空数据目录时 mysqld --initialize-insecure
#   3. 建库 gateway、建号 gateway@127.0.0.1（仅本机）
#   4. 应用 /opt/gateway/schema.sql
#   5. 首次生成 admin 随机口令 -> /etc/gateway/initial-admin.txt
#   6. 同步 api_catalog（44 个端点）
# 安全: 口令不落日志、不落 config.yaml；root 走 auth_socket 本机。
# ============================================================
set -e

DBENV=/etc/gateway/mysql.env
ADMIN_FILE=/etc/gateway/initial-admin.txt
SCHEMA=/opt/gateway/schema.sql
DATA=/var/lib/mysql
LOG_TAG=db-init

log()  { printf '[db-init] %s\n' "$*"; }
warn() { printf '[db-init][warn] %s\n' "$*" >&2; }
die()  { printf '[db-init][FAIL] %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "需要 root"

# ---------- 1. 口令文件（只生成一次） ----------
mkdir -p /etc/gateway /etc/gateway/backups /var/lib/gateway/spool
chmod 700 /etc/gateway/backups
if [ ! -s "$DBENV" ]; then
  umask 077
  PW=$(openssl rand -hex 24)
  printf 'GATEWAY_DB_PASSWORD=%s\n' "$PW" > "$DBENV"
  chmod 600 "$DBENV" "$ADMIN_FILE" 2>/dev/null || true
  log "已生成 $DBENV"
fi
# shellcheck disable=SC1090
. "$DBENV"
[ -n "$GATEWAY_DB_PASSWORD" ] || die "$DBENV 里没有 GATEWAY_DB_PASSWORD"

# ---------- 2. 数据目录与 mysqld ----------
command -v mysqld >/dev/null 2>&1 || die "没装 mysqld（apt install mysql-server）"
if [ ! -d "$DATA/mysql" ]; then
  log "数据目录为空, 执行 mysqld --initialize-insecure"
  mkdir -p "$DATA"
  chown mysql:mysql "$DATA"
  chmod 700 "$DATA"
  mysqld --initialize-insecure --user=mysql >/dev/null 2>&1 || die "mysqld 初始化失败"
fi

if command -v systemctl >/dev/null 2>&1; then
  systemctl start mysql 2>/dev/null || warn "systemctl start mysql 失败, 直接等 socket"
fi
ok=0
for _ in $(seq 1 30); do
  if mysqladmin ping >/dev/null 2>&1; then ok=1; break; fi
  sleep 1
done
[ "$ok" = "1" ] || die "mysqld 30 秒内没起来（journalctl -u mysql）"

# ---------- 3. 建库建号（root 走 auth_socket） ----------
mysql -uroot <<SQL || die "建库/建号失败（root 可能不是 auth_socket）"
CREATE DATABASE IF NOT EXISTS gateway
  CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
CREATE USER IF NOT EXISTS 'gateway'@'127.0.0.1' IDENTIFIED BY '${GATEWAY_DB_PASSWORD}';
ALTER USER 'gateway'@'127.0.0.1' IDENTIFIED BY '${GATEWAY_DB_PASSWORD}';
GRANT SELECT, INSERT, UPDATE, DELETE ON gateway.* TO 'gateway'@'127.0.0.1';
FLUSH PRIVILEGES;
SQL
log "gateway 库与账号就绪"

# ---------- 4. schema（DDL 全部 IF NOT EXISTS, 可重复） ----------
[ -f "$SCHEMA" ] || die "缺 $SCHEMA"
mysql -uroot gateway < "$SCHEMA" || die "应用 schema.sql 失败"
log "schema 已应用"

# ---------- 5. 初始 admin + api_catalog ----------
cd /opt/gateway
GATEWAY_CONFIG=/etc/gateway/config.yaml \
GATEWAY_DB_ENV=$DBENV \
PYTHONPATH=/opt/gateway/vendor:/opt/gateway \
python3 - <<'PYEOF' || die "初始化 admin / api_catalog 失败"
import sys
sys.path.insert(0, '/opt/gateway')
sys.path.insert(0, '/opt/gateway/vendor')
from db import get_database
from auth import init_admin
from api_registry import sync_catalog


class _Log:
    @staticmethod
    def info(msg, *args):
        print('[db-init] ' + (msg % args if args else msg))


db = get_database()
if not db.enabled:
    raise SystemExit('database 段未启用, 检查 /etc/gateway/config.yaml')
try:
    init_admin(db)
    print('[db-init] 初始 admin 就绪')
except Exception as exc:          # 已有 admin 时 init_admin 不覆盖
    print('[db-init][warn] init_admin: %s' % exc)
sync_catalog(db, _Log)
print('[db-init] api_catalog 同步完成')
PYEOF

# ---------- 6. 完成标记 ----------
date '+%Y-%m-%dT%H:%M:%S' > /var/lib/gateway/db-initialized
chmod 644 /var/lib/gateway/db-initialized
log "完成（初始口令见 $ADMIN_FILE, 首次登录后删除）"
