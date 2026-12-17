"""板端 HMI PIN 锁屏 —— 服务端验证与锁定计数。

设计（见 docs/02-API接口文档.md 与 .plan-mode/EVIDENCE.md 第二十一轮）:
- PIN 存 /etc/gateway/hmi-pin.json（0600 root），**不走 MySQL** —— 锁屏必须在
  数据库故障时仍可用；删除该文件即禁用 PIN（也是忘记 PIN 的恢复路径）。
- 哈希复用 auth.hash_password / verify_password（PBKDF2-SHA256）。
- 每次调用重读文件（HMI 与 Web 两个入口、多线程共用一个文件）；
  写操作用模块级锁串行化 + 临时文件原子替换。
- 错误码: PIN_INVALID(400 格式/参数)、PIN_MISMATCH(400 当前 PIN 不符)、
  PIN_WRONG(403 校验失败, 带 attempts_left)、PIN_LOCKED(423, 带 locked_until)。
"""

import json
import os
import re
import tempfile
import threading
import time

import auth as A

PIN_PATH = "/etc/gateway/hmi-pin.json"
PIN_RE = re.compile(r"^\d{4,6}$")
MAX_FAILED = 5
LOCK_SECONDS = 300
AUTOLOCK_MIN = 0      # 0 = 关闭空闲自动锁
AUTOLOCK_MAX = 120

_lock = threading.Lock()


class PinError(Exception):
    def __init__(self, code, message, status=400, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra


# ---------------- 基础 ----------------
def _pin_path():
    return os.environ.get("GATEWAY_HMI_PIN") or PIN_PATH


def _now():
    return time.time()


def _iso(ts):
    if not ts:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _empty():
    return {"version": 1, "hash": None, "view_required": False,
            "autolock_minutes": 0, "failed": 0, "locked_until": None,
            "updated_at": None}


def _load():
    """读 PIN 文件；不存在/损坏一律按未设置处理（自愈）。"""
    try:
        with open(_pin_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return _empty()
    state = _empty()
    if isinstance(data, dict):
        state.update({k: data.get(k) for k in state if k in data})
    if not state.get("hash"):
        state["hash"] = None
    return state


def _save(state):
    state["updated_at"] = _iso(_now())
    path = _pin_path()
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".hmi-pin.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------- 状态查询 ----------------
def _lock_active(state):
    lu = state.get("locked_until")
    try:
        return bool(lu) and lu > _now()
    except TypeError:
        return False


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def status():
    """返回对外状态（不含 hash/failed 细节）。"""
    state = _load()
    return {
        "enabled": bool(state.get("hash")),
        "view_required": bool(state.get("view_required")),
        "autolock_minutes": _as_int(state.get("autolock_minutes")),
        "locked": _lock_active(state),
        "locked_until": _iso(state.get("locked_until")) if _lock_active(state) else None,
        "updated_at": state.get("updated_at"),
    }


# ---------------- 校验 ----------------
def _raise_if_locked(state):
    if _lock_active(state):
        remaining = int(state["locked_until"] - _now())
        raise PinError("PIN_LOCKED",
                       "错误次数过多，已锁定，请 %d 秒后再试" % remaining,
                       423, locked_until=_iso(state["locked_until"]),
                       retry_after=remaining)


def verify(pin):
    """HMI 解锁校验。成功返回 status；失败抛 PinError。"""
    with _lock:
        state = _load()
        if not state.get("hash"):
            return status()          # 未设置 PIN：直通
        _raise_if_locked(state)
        if isinstance(pin, str) and A.verify_password(pin, state["hash"]):
            state["failed"] = 0
            state["locked_until"] = None
            _save(state)
            return status()
        state["failed"] = int(state.get("failed") or 0) + 1
        if state["failed"] >= MAX_FAILED:
            state["locked_until"] = _now() + LOCK_SECONDS
            _save(state)
            raise PinError("PIN_LOCKED",
                           "连续错误 %d 次，锁定 %d 秒" % (MAX_FAILED, LOCK_SECONDS),
                           423, locked_until=_iso(state["locked_until"]),
                           retry_after=LOCK_SECONDS)
        _save(state)
        left = MAX_FAILED - state["failed"]
        raise PinError("PIN_WRONG", "PIN 错误，还可尝试 %d 次" % left,
                       403, attempts_left=left)


# ---------------- 管理（Web 管理员） ----------------
def _check_format(pin):
    if not isinstance(pin, str) or not PIN_RE.match(pin):
        raise PinError("PIN_INVALID", "PIN 须为 4~6 位数字", 400, fields=["pin"])


def _check_current(state, current):
    """已设置 PIN 时校验当前 PIN；忽略 HMI 侧锁定状态（管理员权威）。"""
    if not state.get("hash"):
        return
    if not isinstance(current, str) or not A.verify_password(current, state["hash"]):
        raise PinError("PIN_MISMATCH", "当前 PIN 不正确", 400, fields=["current"])


def _check_autolock(minutes):
    if minutes is None:
        return None
    try:
        value = int(minutes)
    except (TypeError, ValueError):
        raise PinError("PIN_INVALID", "autolock_minutes 须为整数", 400,
                       fields=["autolock_minutes"])
    if value < AUTOLOCK_MIN or value > AUTOLOCK_MAX:
        raise PinError("PIN_INVALID",
                       "autolock_minutes 须在 %d~%d 之间" % (AUTOLOCK_MIN, AUTOLOCK_MAX),
                       400, fields=["autolock_minutes"])
    return value


def set_pin(new, current=None, view_required=None, autolock_minutes=None):
    """设置/修改 PIN；已设置时须带当前 PIN。可同时改开关。"""
    _check_format(new)
    autolock = _check_autolock(autolock_minutes)
    with _lock:
        state = _load()
        _check_current(state, current)
        state["hash"] = A.hash_password(new)
        if view_required is not None:
            state["view_required"] = bool(view_required)
        if autolock is not None:
            state["autolock_minutes"] = autolock
        state["failed"] = 0
        state["locked_until"] = None
        _save(state)
    return status()


def set_options(view_required=None, autolock_minutes=None):
    """只改开关（需已设置 PIN）。"""
    autolock = _check_autolock(autolock_minutes)
    with _lock:
        state = _load()
        if not state.get("hash"):
            raise PinError("PIN_NOT_SET", "尚未设置 PIN", 400)
        if view_required is not None:
            state["view_required"] = bool(view_required)
        if autolock is not None:
            state["autolock_minutes"] = autolock
        _save(state)
    return status()


def clear_pin(current):
    """清除 PIN（需当前 PIN）；删除文件即禁用。"""
    with _lock:
        state = _load()
        if not state.get("hash"):
            return status()
        _check_current(state, current)
        try:
            os.unlink(_pin_path())
        except OSError:
            pass
    return status()
