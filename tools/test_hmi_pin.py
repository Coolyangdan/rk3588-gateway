#!/usr/bin/env python3
"""hmi_pin 纯逻辑测试：临时文件 + GATEWAY_HMI_PIN env，不碰 MySQL/网络。

覆盖：状态自愈、设置/校验、5 错锁定 423、解锁清零、view_required/autolock、
当前 PIN 校验、清除、格式校验、哈希不落明文、损坏文件自愈。
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "project", "gateway"))

import hmi_pin as P  # noqa: E402

CHECKS = []
FAILED = []


def check(name, cond, detail=""):
    CHECKS.append(name)
    if cond:
        print("PASS %s" % name)
    else:
        FAILED.append(name)
        print("FAIL %s  %s" % (name, detail))


def expect_pin_error(name, fn, code, status):
    try:
        fn()
    except P.PinError as exc:
        check(name, exc.code == code and exc.status == status,
              "got %s/%s" % (exc.code, exc.status))
        return exc
    check(name, False, "no PinError raised")
    return None


def main():
    tmp = tempfile.mkdtemp(prefix="hmi-pin-test-")
    pin_file = os.path.join(tmp, "hmi-pin.json")
    os.environ["GATEWAY_HMI_PIN"] = pin_file

    st = P.status()
    check("missing.disabled", st["enabled"] is False and st["locked"] is False)
    check("verify.passthrough_when_disabled", P.verify("0000")["enabled"] is False)

    expect_pin_error("set.bad_format_short", lambda: P.set_pin("123"), "PIN_INVALID", 400)
    expect_pin_error("set.bad_format_alpha", lambda: P.set_pin("12ab"), "PIN_INVALID", 400)
    expect_pin_error("set.bad_autolock", lambda: P.set_pin("1234", autolock_minutes=999),
                     "PIN_INVALID", 400)

    st = P.set_pin("1234")
    check("set.enabled", st["enabled"] is True and st["view_required"] is False)
    mode = os.stat(pin_file).st_mode & 0o777
    if os.name == "nt":
        # Windows 无 POSIX 权限位，os.chmod(0o600) 呈现为 0o666；
        # 0600 语义由板端 P0 C8 实测（stat 校验）。
        check("set.file_mode_600", mode in (0o600, 0o666), "mode=%o (nt)" % mode)
    else:
        check("set.file_mode_600", mode == 0o600, "mode=%o" % mode)
    with open(pin_file, "r", encoding="utf-8") as fh:
        raw = fh.read()
    check("set.no_plaintext", "1234" not in raw and "pbkdf2_sha256" in raw)

    check("verify.ok", P.verify("1234")["enabled"] is True)
    exc = expect_pin_error("verify.wrong1", lambda: P.verify("0000"), "PIN_WRONG", 403)
    check("verify.attempts_left_4", exc.extra.get("attempts_left") == 4,
          str(exc.extra))
    expect_pin_error("verify.wrong2", lambda: P.verify("0000"), "PIN_WRONG", 403)
    expect_pin_error("verify.wrong3", lambda: P.verify("0000"), "PIN_WRONG", 403)
    expect_pin_error("verify.wrong4", lambda: P.verify("0000"), "PIN_WRONG", 403)
    exc = expect_pin_error("verify.wrong5_locks", lambda: P.verify("0000"), "PIN_LOCKED", 423)
    check("verify.lock_retry_after", exc.extra.get("retry_after") == P.LOCK_SECONDS,
          str(exc.extra))
    expect_pin_error("verify.correct_also_locked", lambda: P.verify("1234"),
                     "PIN_LOCKED", 423)
    check("status.locked", P.status()["locked"] is True
          and P.status()["locked_until"] is not None)

    # 手动把锁定过期（模拟 5 分钟后）
    with open(pin_file, "r", encoding="utf-8") as fh:
        state = json.load(fh)
    state["locked_until"] = 1  # 1970，必然过期
    with open(pin_file, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    check("verify.ok_after_lock_expired", P.verify("1234")["enabled"] is True)
    with open(pin_file, "r", encoding="utf-8") as fh:
        state = json.load(fh)
    check("verify.failed_reset", state["failed"] == 0 and state["locked_until"] is None)

    st = P.set_options(view_required=True, autolock_minutes=10)
    check("options.set", st["view_required"] is True and st["autolock_minutes"] == 10)
    st = P.set_options(view_required=False)
    check("options.partial", st["view_required"] is False and st["autolock_minutes"] == 10)

    expect_pin_error("set.wrong_current", lambda: P.set_pin("5678", current="0000"),
                     "PIN_MISMATCH", 400)
    check("set.change_with_current",
          P.set_pin("5678", current="1234")["enabled"] is True)
    check("verify.new_pin", P.verify("5678")["enabled"] is True)

    expect_pin_error("clear.wrong_current", lambda: P.clear_pin("0000"),
                     "PIN_MISMATCH", 400)
    check("clear.ok", P.clear_pin("5678")["enabled"] is False)
    check("clear.file_gone", not os.path.exists(pin_file))
    check("status.disabled_after_clear", P.status()["enabled"] is False)

    expect_pin_error("options.when_disabled", lambda: P.set_options(view_required=True),
                     "PIN_NOT_SET", 400)

    # 手改 autolock_minutes 为脏值：status 收敛为 0，不抛 500
    P.set_pin("2468", view_required=True, autolock_minutes=30)
    with open(pin_file, "r", encoding="utf-8") as fh:
        state = json.load(fh)
    state["autolock_minutes"] = "abc"
    with open(pin_file, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    st = P.status()
    check("status.corrupt_autolock_zero", st["autolock_minutes"] == 0
          and st["enabled"] is True, str(st))

    # 手改 locked_until 为脏值：不得抛异常，按未锁定处理
    with open(pin_file, "r", encoding="utf-8") as fh:
        state = json.load(fh)
    state["locked_until"] = "not-a-time"
    with open(pin_file, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    st = P.status()
    check("status.corrupt_locked_until_ok", st["locked"] is False, str(st))

    with open(pin_file, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    check("corrupt.self_heal", P.status()["enabled"] is False)

    print("OK hmi_pin checks=%d failed=%d" % (len(CHECKS), len(FAILED)))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
