#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""认证与账号: 用户、PBKDF2 哈希、登录锁定、会话/CSRF、审计与接口调用记录。

存储全部在 MySQL（users/sessions/audit_logs/api_calls）。Web 层只调用
这里的函数，不直接拼 SQL：
    authenticate() -> 校验密码与锁定
    create_session() / get_session() / delete_session()
    hash_password() / verify_password()
    audit() / record_api_call()
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
from datetime import datetime, timedelta

try:
    from common import get_logger
except ImportError:  # 直接 import 时
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from common import get_logger

log = get_logger("auth")

ITERATIONS = 200000
IDLE_SECONDS = 30 * 60          # 会话空闲过期
ABSOLUTE_SECONDS = 12 * 3600    # 会话绝对有效期
MAX_FAILED = 5                  # 连续失败次数
LOCK_SECONDS = 5 * 60           # 锁定时间
ROLES = ("admin", "engineer", "viewer")
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
INITIAL_ADMIN_FILE = "/etc/gateway/initial-admin.txt"


class AuthError(Exception):
    def __init__(self, code, message, status=401):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ---------------- 密码哈希 ----------------
def hash_password(password, iterations=ITERATIONS):
    """返回 pbkdf2_sha256$iterations$salt_b64$hash_b64。"""
    if not isinstance(password, str) or not password:
        raise ValueError("密码不能为空")
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
    return "pbkdf2_sha256$%d$%s$%s" % (
        int(iterations),
        _b64e(salt),
        _b64e(dk),
    )


def verify_password(password, encoded):
    try:
        algo, iters, salt_b64, hash_b64 = (encoded or "").split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), _b64d(salt_b64), int(iters))
        return hmac.compare_digest(dk, _b64d(hash_b64))
    except Exception:
        return False


def _b64e(raw):
    import base64
    return base64.b64encode(raw).decode("ascii")


def _b64d(text):
    import base64
    return base64.b64decode(text.encode("ascii"))


# ---------------- 时间 ----------------
def now():
    return datetime.now()


def now_str(dt=None):
    return (dt or now()).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def parse_dt(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(str(value), fmt)
        except ValueError:
            continue
    return None


# ---------------- 用户 ----------------
def _row_user(row):
    if not row:
        return None
    out = dict(row)
    out.pop("password_hash", None)
    return out


def get_user(db, username):
    return db.query_one("SELECT * FROM users WHERE username=%s", (username,))


def list_users(db):
    return [_row_user(r) for r in db.query(
        "SELECT id, username, display_name, role, must_change_password, disabled, "
        "failed_attempts, locked_until, last_login_at, created_at, updated_at "
        "FROM users ORDER BY id")]


def create_user(db, username, password, role="viewer",
                display_name=None, must_change=True):
    if not USERNAME_RE.match(username or ""):
        raise AuthError("INVALID_USERNAME", "用户名需 3-32 位字母数字或 _.-", 400)
    if role not in ROLES:
        raise AuthError("INVALID_ROLE", "角色必须是 %s" % "/".join(ROLES), 400)
    if get_user(db, username):
        raise AuthError("USER_EXISTS", "用户已存在", 409)
    db.execute(
        "INSERT INTO users (username, display_name, role, password_hash, "
        "must_change_password) VALUES (%s, %s, %s, %s, %s)",
        (username, display_name, role, hash_password(password), 1 if must_change else 0))
    return get_user(db, username)


def update_user(db, username, role=None, display_name=None, disabled=None):
    user = get_user(db, username)
    if not user:
        raise AuthError("USER_NOT_FOUND", "用户不存在", 404)
    sets, args = [], []
    if role is not None:
        if role not in ROLES:
            raise AuthError("INVALID_ROLE", "角色非法", 400)
        if user["role"] == "admin" and role != "admin":
            _assert_not_last_admin(db, user["id"])
        sets.append("role=%s")
        args.append(role)
    if display_name is not None:
        sets.append("display_name=%s")
        args.append(display_name)
    if disabled is not None:
        if int(disabled) and user["role"] == "admin":
            _assert_not_last_admin(db, user["id"])
        sets.append("disabled=%s")
        args.append(1 if disabled else 0)
    if not sets:
        return _row_user(user)
    args.append(user["id"])
    db.execute("UPDATE users SET %s WHERE id=%%s" % ", ".join(sets), args)
    return _row_user(get_user(db, username))


def delete_user(db, username):
    user = get_user(db, username)
    if not user:
        raise AuthError("USER_NOT_FOUND", "用户不存在", 404)
    if user["role"] == "admin":
        _assert_not_last_admin(db, user["id"])
    db.execute("DELETE FROM users WHERE id=%s", (user["id"],))


def reset_password(db, username, new_password, must_change=True):
    user = get_user(db, username)
    if not user:
        raise AuthError("USER_NOT_FOUND", "用户不存在", 404)
    db.execute(
        "UPDATE users SET password_hash=%s, must_change_password=%s, "
        "failed_attempts=0, locked_until=NULL WHERE id=%s",
        (hash_password(new_password), 1 if must_change else 0, user["id"]))


def change_password(db, user_id, old_password, new_password):
    user = db.query_one("SELECT * FROM users WHERE id=%s", (user_id,))
    if not user:
        raise AuthError("AUTH_REQUIRED", "会话已失效", 401)
    if not verify_password(old_password, user["password_hash"]):
        raise AuthError("AUTH_INVALID", "原密码不正确", 403)
    if len(new_password or "") < 8:
        raise AuthError("WEAK_PASSWORD", "新密码至少 8 位", 400)
    db.execute(
        "UPDATE users SET password_hash=%s, must_change_password=0, "
        "failed_attempts=0, locked_until=NULL WHERE id=%s",
        (hash_password(new_password), user_id))


def _assert_not_last_admin(db, user_id):
    row = db.query_one("SELECT COUNT(*) AS n FROM users WHERE role='admin' AND disabled=0")
    if row and int(row["n"]) <= 1:
        raise AuthError("LAST_ADMIN", "不能删除/降级最后一个管理员", 409)


# ---------------- 登录与会话 ----------------
def authenticate(db, username, password, ip=None):
    user = get_user(db, username)
    if not user or user.get("disabled"):
        _audit_safe(db, "auth.login_failed", username=username, ip=ip,
                    result="denied", detail={"reason": "unknown_or_disabled"})
        raise AuthError("AUTH_INVALID", "用户名或密码错误", 401)

    locked = parse_dt(user.get("locked_until"))
    if locked and locked > now():
        wait = int((locked - now()).total_seconds())
        _audit_safe(db, "auth.login_failed", username=username, ip=ip,
                    result="denied", detail={"reason": "locked"})
        raise AuthError("ACCOUNT_LOCKED",
                        "账号已锁定，%d 秒后重试" % max(wait, 1), 423)

    if not verify_password(password, user["password_hash"]):
        fails = int(user.get("failed_attempts") or 0) + 1
        if fails >= MAX_FAILED:
            until = now_str(now() + timedelta(seconds=LOCK_SECONDS))
            db.execute("UPDATE users SET failed_attempts=0, locked_until=%s WHERE id=%s",
                       (until, user["id"]))
            _audit_safe(db, "auth.login_failed", username=username, ip=ip,
                        result="denied", detail={"reason": "locked_now"})
            raise AuthError("ACCOUNT_LOCKED",
                            "连续失败 %d 次，账号锁定 %d 分钟" % (MAX_FAILED, LOCK_SECONDS // 60),
                            423)
        db.execute("UPDATE users SET failed_attempts=%s WHERE id=%s", (fails, user["id"]))
        _audit_safe(db, "auth.login_failed", username=username, ip=ip,
                    result="denied", detail={"fails": fails})
        raise AuthError("AUTH_INVALID", "用户名或密码错误", 401)

    db.execute(
        "UPDATE users SET failed_attempts=0, locked_until=NULL, last_login_at=%s WHERE id=%s",
        (now_str(), user["id"]))
    _audit_safe(db, "auth.login", user_id=user["id"], username=username, ip=ip)
    return _row_user(user)


def create_session(db, user_id, ip=None, user_agent=None):
    sid = secrets.token_urlsafe(32)[:43]
    csrf = secrets.token_urlsafe(32)[:43]
    expires = now_str(now() + timedelta(seconds=ABSOLUTE_SECONDS))
    db.execute(
        "INSERT INTO sessions (sid, user_id, csrf_token, ip, user_agent, expires_at) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (sid, user_id, csrf, ip, (user_agent or "")[:255], expires))
    return {"sid": sid, "csrf_token": csrf, "expires_at": expires}


def get_session(db, sid):
    """校验会话并刷新 last_seen_at；过期/禁用返回 None。"""
    if not sid:
        return None
    row = db.query_one(
        "SELECT s.sid, s.csrf_token, s.expires_at, s.last_seen_at, "
        "u.id AS user_id, u.username, u.display_name, u.role, u.disabled, "
        "u.must_change_password "
        "FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.sid=%s", (sid,))
    if not row or row.get("disabled"):
        return None
    now_dt = now()
    expires = parse_dt(row.get("expires_at"))
    last_seen = parse_dt(row.get("last_seen_at"))
    if not expires or expires <= now_dt:
        db.execute("DELETE FROM sessions WHERE sid=%s", (sid,))
        return None
    if not last_seen or last_seen + timedelta(seconds=IDLE_SECONDS) <= now_dt:
        db.execute("DELETE FROM sessions WHERE sid=%s", (sid,))
        return None
    # 高频轮询请求不逐次写库：last_seen_at 每 10 秒刷新一次即可，
    # 空闲超时仍按数据库里的 last_seen_at 判断，最多 10 秒的提前/延后误差。
    if not last_seen or (now_dt - last_seen).total_seconds() >= 10:
        db.execute("UPDATE sessions SET last_seen_at=%s WHERE sid=%s", (now_str(), sid))
    return row


def delete_session(db, sid):
    db.execute("DELETE FROM sessions WHERE sid=%s", (sid,))


def purge_expired_sessions(db):
    return db.execute("DELETE FROM sessions WHERE expires_at < %s", (now_str(),))


# ---------------- 审计 / 调用记录 ----------------
def audit(db, action, user_id=None, username=None, target=None, result="ok",
          detail=None, ip=None, request_id=None):
    """写入审计行；同时维护 prev_hash/entry_hash 哈希链（见 audit_chain.py）。"""
    try:
        import audit_chain
    except ImportError:
        import sys as _sys
        _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import audit_chain
    audit_chain.append(db, {
        "request_id": request_id, "user_id": user_id, "username": username,
        "ip": ip, "action": action, "target": target, "result": result,
        "detail": detail,
    })


def _audit_safe(db, action, **kwargs):
    """审计失败不能影响主流程（比如 MySQL 刚断的瞬间）。"""
    try:
        audit(db, action, **kwargs)
    except Exception as exc:
        log.warning("审计写入失败(%s): %s", action, exc)


def record_api_call(db, method, path, status, duration_ms, user_id=None, ip=None,
                    api_name=None, error_code=None, request_id=None):
    db.execute(
        "INSERT INTO api_calls (request_id, method, path, api_name, user_id, ip, "
        "status, duration_ms, error_code) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (request_id, method, path, api_name, user_id, ip, int(status),
         int(duration_ms), error_code))


def record_api_call_safe(db, *args, **kwargs):
    try:
        record_api_call(db, *args, **kwargs)
    except Exception as exc:
        log.warning("接口调用记录写入失败: %s", exc)


# ---------------- 首次管理员 ----------------
def init_admin(db, path=INITIAL_ADMIN_FILE):
    """users 为空时创建 admin，随机密码写 0600 文件。返回 (username, password)。"""
    row = db.query_one("SELECT COUNT(*) AS n FROM users")
    if row and int(row["n"]) > 0:
        return None
    password = secrets.token_urlsafe(12)
    create_user(db, "admin", password, role="admin",
                display_name="管理员", must_change=True)
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("username: admin\npassword: %s\n" % password)
        os.chmod(path, 0o600)
    except OSError as exc:
        log.warning("初始密码文件写入失败: %s", exc)
    log.info("已创建初始管理员 admin，密码写入 %s（首次登录必须改密）", path)
    return "admin", password
