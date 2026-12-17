#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""common.update_state 并发读改写自测（Linux flock / Windows msvcrt）。"""
import os
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "project", "gateway"))

import common  # noqa: E402

passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print("PASS %s" % name)
    else:
        failed += 1
        print("FAIL %s %s" % (name, detail))


def main():
    base = os.path.join(tempfile.gettempdir(), "gw-state-" + os.urandom(4).hex())
    os.makedirs(base)
    path = os.path.join(base, "state.json")

    common.write_state({"keep": "x"}, path)

    def add_one(i):
        def mutate(st):
            st["n%d" % i] = i
            st["keep"] = st.get("keep") or "x"
        common.update_state(mutate, path)

    threads = [threading.Thread(target=add_one, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    st = common.read_state(path)
    check("concurrent.all_keys", all(st.get("n%d" % i) == i for i in range(20)),
          sorted(st))
    check("concurrent.preserve", st.get("keep") == "x", st)

    def replace(st):
        return {"replaced": True}

    common.update_state(replace, path)
    check("mutator.replace", common.read_state(path) == {"replaced": True},
          common.read_state(path))
    print("OK common_state checks=%d failed=%d" % (passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
