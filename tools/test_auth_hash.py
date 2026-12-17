#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""口令哈希单测（不连 MySQL）: 格式、校验、错口令、被篡改的哈希。

    python tools/test_auth_hash.py
成功输出: OK auth_hash iterations=200000
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "project" / "gateway"))

import auth  # noqa: E402


def main():
    encoded = auth.hash_password("S3cret-pass!")
    parts = encoded.split("$")
    assert len(parts) == 4 and parts[0] == "pbkdf2_sha256", "哈希格式不对: %s" % encoded
    assert int(parts[1]) == auth.ITERATIONS, "迭代次数不对"
    assert auth.verify_password("S3cret-pass!", encoded), "正确口令校验失败"
    assert not auth.verify_password("wrong-pass", encoded), "错口令不应通过"
    assert not auth.verify_password("S3cret-pass!", encoded[:-4] + "AAAA"), "篡改哈希不应通过"
    assert auth.hash_password("S3cret-pass!") != encoded, "salt 必须随机"

    assert not auth.verify_password("x", "plaintext"), "非 PBKDF2 格式必须拒绝"
    assert not auth.verify_password("x", ""), "空哈希必须拒绝"

    print("OK auth_hash iterations=%d" % auth.ITERATIONS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
