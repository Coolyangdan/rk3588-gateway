-- ============================================================
-- RK3588 智能网关业务库 schema（MySQL 8.0.46）
-- 安装位置: /opt/gateway/schema.sql
-- 由 /opt/gateway/db-init.sh 以 root(auth_socket) 应用到 gateway 库。
-- 幂等: 可重复执行；版本行写入 schema_migrations。
--
-- 边界: 这里只存「业务数据」（账号/会话/接口目录/调用记录/
-- 审计/采集历史/报警）。断网续传队列仍在 SQLite queue.db，
-- 两者职责不重叠。
-- ============================================================

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INT UNSIGNED NOT NULL,
    applied_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    note        VARCHAR(255) NULL,
    PRIMARY KEY (version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS users (
    id                    BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    username              VARCHAR(32) NOT NULL,
    display_name          VARCHAR(64) NULL,
    role                  ENUM('admin','engineer','viewer') NOT NULL DEFAULT 'viewer',
    password_hash         VARCHAR(255) NOT NULL,
    must_change_password  TINYINT(1) NOT NULL DEFAULT 1,
    disabled              TINYINT(1) NOT NULL DEFAULT 0,
    failed_attempts       INT UNSIGNED NOT NULL DEFAULT 0,
    locked_until          DATETIME(3) NULL,
    last_login_at         DATETIME(3) NULL,
    created_at            DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at            DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                          ON UPDATE CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    UNIQUE KEY uk_users_username (username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS sessions (
    sid           CHAR(43) NOT NULL,
    user_id       BIGINT UNSIGNED NOT NULL,
    csrf_token    CHAR(43) NOT NULL,
    ip            VARCHAR(45) NULL,
    user_agent    VARCHAR(255) NULL,
    created_at    DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    last_seen_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    expires_at    DATETIME(3) NOT NULL,
    PRIMARY KEY (sid),
    KEY idx_sessions_user (user_id),
    KEY idx_sessions_expires (expires_at),
    CONSTRAINT fk_sessions_user FOREIGN KEY (user_id)
        REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS api_catalog (
    id           INT UNSIGNED NOT NULL AUTO_INCREMENT,
    name         VARCHAR(64) NOT NULL,
    method       VARCHAR(8) NOT NULL,
    path         VARCHAR(128) NOT NULL,
    permission   VARCHAR(16) NOT NULL DEFAULT 'viewer',
    description  VARCHAR(255) NULL,
    enabled      TINYINT(1) NOT NULL DEFAULT 1,
    updated_at   DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                 ON UPDATE CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    UNIQUE KEY uk_api_catalog_name (name),
    UNIQUE KEY uk_api_catalog_route (method, path)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS audit_logs (
    id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    ts          DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    request_id  CHAR(36) NULL,
    user_id     BIGINT UNSIGNED NULL,
    username    VARCHAR(32) NULL,
    ip          VARCHAR(45) NULL,
    action      VARCHAR(64) NOT NULL,
    target      VARCHAR(128) NULL,
    result      ENUM('ok','denied','error') NOT NULL DEFAULT 'ok',
    detail      JSON NULL,
    prev_hash   CHAR(64) NULL,
    entry_hash  CHAR(64) NULL,
    PRIMARY KEY (id),
    KEY idx_audit_ts (ts),
    KEY idx_audit_user_ts (username, ts),
    KEY idx_audit_action (action),
    CONSTRAINT fk_audit_user FOREIGN KEY (user_id)
        REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS api_calls (
    id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    ts           DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    request_id   CHAR(36) NULL,
    method       VARCHAR(8) NOT NULL,
    path         VARCHAR(128) NOT NULL,
    api_name     VARCHAR(64) NULL,
    user_id      BIGINT UNSIGNED NULL,
    ip           VARCHAR(45) NULL,
    status       SMALLINT UNSIGNED NOT NULL,
    duration_ms  INT UNSIGNED NOT NULL DEFAULT 0,
    error_code   VARCHAR(32) NULL,
    PRIMARY KEY (id),
    KEY idx_calls_ts (ts),
    KEY idx_calls_api_ts (api_name, ts),
    KEY idx_calls_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS slave_history (
    id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    ts           DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    slave_id     VARCHAR(32) NOT NULL,
    temperature  DECIMAL(5,1) NULL,
    pressure     DECIMAL(5,1) NULL,
    level        TINYINT UNSIGNED NOT NULL DEFAULT 0,
    raw          JSON NULL,
    PRIMARY KEY (id),
    KEY idx_history_slave_ts (slave_id, ts),
    KEY idx_history_ts (ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS alerts (
    id               BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    ts               DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    slave_id         VARCHAR(32) NOT NULL,
    rule_name        VARCHAR(64) NOT NULL,
    level            TINYINT UNSIGNED NOT NULL DEFAULT 1,
    severity         TINYINT UNSIGNED NOT NULL DEFAULT 2,
    message          VARCHAR(255) NULL,
    value            DECIMAL(10,2) NULL,
    acknowledged_at  DATETIME(3) NULL,
    acknowledged_by  VARCHAR(32) NULL,
    PRIMARY KEY (id),
    KEY idx_alerts_ts (ts),
    KEY idx_alerts_slave_ts (slave_id, ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

INSERT INTO schema_migrations (version, note)
VALUES (1, 'initial schema: users/sessions/api_catalog/audit_logs/api_calls/slave_history/alerts')
ON DUPLICATE KEY UPDATE note = VALUES(note);

-- ---- 迁移 v2: alerts.severity（1 低 / 2 中 / 3 高）----
-- 幂等：列已存在时跳过加列与回填；schema_migrations 用 NOT EXISTS 守卫。
SET @gw_has_severity := (
    SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'alerts' AND COLUMN_NAME = 'severity');
SET @gw_sql := IF(@gw_has_severity = 0,
    'ALTER TABLE alerts ADD COLUMN severity TINYINT UNSIGNED NOT NULL DEFAULT 2 AFTER level',
    'DO 0');
PREPARE gw_stmt FROM @gw_sql;
EXECUTE gw_stmt;
DEALLOCATE PREPARE gw_stmt;
SET @gw_sql := IF(@gw_has_severity = 0,
    'UPDATE alerts SET severity = IF(level >= 2, 3, 2)',
    'DO 0');
PREPARE gw_stmt FROM @gw_sql;
EXECUTE gw_stmt;
DEALLOCATE PREPARE gw_stmt;
INSERT INTO schema_migrations (version, note)
SELECT 2, 'alerts.severity: 1 low / 2 medium / 3 high; backfill level>=2 -> high'
FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = 2);

-- ---- 迁移 v3: 报警生命周期（fingerprint / first_seen / last_seen / count / cleared_at）----
SET @gw_cols := (
    SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'alerts'
      AND COLUMN_NAME IN ('fingerprint','first_seen','last_seen','count','cleared_at'));
SET @gw_sql := IF(@gw_cols < 5,
    'ALTER TABLE alerts ADD COLUMN fingerprint VARCHAR(128) NULL, ADD COLUMN first_seen DATETIME(3) NULL, ADD COLUMN last_seen DATETIME(3) NULL, ADD COLUMN `count` INT UNSIGNED NOT NULL DEFAULT 1, ADD COLUMN cleared_at DATETIME(3) NULL',
    'DO 0');
PREPARE gw_stmt FROM @gw_sql;
EXECUTE gw_stmt;
DEALLOCATE PREPARE gw_stmt;
SET @gw_sql := IF(@gw_cols < 5,
    'UPDATE alerts SET first_seen=ts, last_seen=ts WHERE first_seen IS NULL',
    'DO 0');
PREPARE gw_stmt FROM @gw_sql;
EXECUTE gw_stmt;
DEALLOCATE PREPARE gw_stmt;
SET @gw_has_idx := (
    SELECT COUNT(*) FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'alerts'
      AND INDEX_NAME = 'idx_alerts_fingerprint');
SET @gw_sql := IF(@gw_has_idx = 0,
    'ALTER TABLE alerts ADD INDEX idx_alerts_fingerprint (fingerprint, cleared_at)',
    'DO 0');
PREPARE gw_stmt FROM @gw_sql;
EXECUTE gw_stmt;
DEALLOCATE PREPARE gw_stmt;
INSERT INTO schema_migrations (version, note)
SELECT 3, 'alerts lifecycle: fingerprint/first_seen/last_seen/count/cleared_at'
FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = 3);

-- ---- 迁移 v4: 审计哈希链（prev_hash / entry_hash）----
SET @gw_has_chain := (
    SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'audit_logs'
      AND COLUMN_NAME IN ('prev_hash','entry_hash'));
SET @gw_sql := IF(@gw_has_chain < 2,
    'ALTER TABLE audit_logs ADD COLUMN prev_hash CHAR(64) NULL, ADD COLUMN entry_hash CHAR(64) NULL',
    'DO 0');
PREPARE gw_stmt FROM @gw_sql;
EXECUTE gw_stmt;
DEALLOCATE PREPARE gw_stmt;
SET @gw_sql := IF(@gw_has_chain < 2,
    'ALTER TABLE audit_logs ADD INDEX idx_audit_chain (entry_hash)',
    'DO 0');
PREPARE gw_stmt FROM @gw_sql;
EXECUTE gw_stmt;
DEALLOCATE PREPARE gw_stmt;
INSERT INTO schema_migrations (version, note)
SELECT 4, 'audit hash chain: prev_hash/entry_hash'
FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = 4);
