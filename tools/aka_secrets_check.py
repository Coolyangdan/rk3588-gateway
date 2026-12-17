#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
aka_secrets_check.py —— 软 SIM 密钥(K/OPc)自检与生成工具

为什么要它:
  EAP-AKA 走软 SIM 时, 正确性完全压在两个 16 字节上: K 和 OPc。
  现实中最常见的两个坑是
    1) 把运营商给的 OP 当成 OPc 直接填进去(差一次 AES, 认证必然失败)
    2) secrets 里的 id 和连接配置的 eap_id 不一致(IMSI 差一位就静默失败)
  这个脚本就干三件事: 自证 AES/OPc 算得对、把 OP 算成 OPc、核对 secrets 与配置一致。

子命令:
  --selftest                 用 FIPS-197 与 3GPP TS 35.208 的公开向量自证, 退出码 0=全对
  --opc <K32hex> <OP32hex>   算 OPc(= E_K(OP) ⊕ OP)
  --gen [--imsi <15位>]      随机造一对 K/OPc, 打印可直接喂给 install-ipsec.sh 的写法
  --check [--dir DIR]        扫描 swanctl 的 secrets 与 conf.d, 校验结构/长度/IMSI 一致性
  --json                     与 --check/--gen 合用, 输出机器可读 JSON

只用标准库(板端 python3.10 直接能跑), AES-128 是实现出来的, 不依赖 cryptography。
"""
import argparse
import glob
import json
import os
import re
import secrets
import sys

# ----------------------------------------------------------------------------
# AES-128(FIPS-197), 只需要前向加密(CTR/ECB 单块), 足够算 OPc
# ----------------------------------------------------------------------------
def _xtime(a):
    a <<= 1
    if a & 0x100:
        a ^= 0x11B
    return a & 0xFF


def _gmul(a, b):
    r = 0
    for _ in range(8):
        if b & 1:
            r ^= a
        b >>= 1
        a = _xtime(a)
    return r


def _build_sbox():
    inv = [0] * 256
    for x in range(1, 256):
        # GF(2^8) 乘法逆: x^254
        p = 1
        for _ in range(254):
            p = _gmul(p, x)
        inv[x] = p
    sbox = [0] * 256
    for x in range(256):
        b = inv[x]
        s = b
        for sh in (1, 2, 3, 4):
            s ^= ((b << sh) | (b >> (8 - sh))) & 0xFF
        sbox[x] = s ^ 0x63
    return sbox


SBOX = _build_sbox()


def _expand_key(key):
    if len(key) != 16:
        raise ValueError("AES-128 需要 16 字节密钥, 收到 %d 字节" % len(key))
    w = [list(key[i * 4:i * 4 + 4]) for i in range(4)]
    rcon = 1
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = t[1:] + t[:1]
            t = [SBOX[b] for b in t]
            t[0] ^= rcon
            rcon = _xtime(rcon)
        w.append([w[i - 4][j] ^ t[j] for j in range(4)])
    return w


def aes128_encrypt(key, block):
    if len(block) != 16:
        raise ValueError("AES 单块 16 字节, 收到 %d 字节" % len(block))
    w = _expand_key(key)
    s = list(block)
    for r in range(11):
        if r > 0:
            s = [SBOX[b] for b in s]
            s = [s[(i + 4 * (i % 4)) % 16] for i in range(16)]
            if r < 10:
                ns = []
                for c in range(4):
                    col = s[c * 4:c * 4 + 4]
                    ns.append(_gmul(col[0], 2) ^ _gmul(col[1], 3) ^ col[2] ^ col[3])
                    ns.append(col[0] ^ _gmul(col[1], 2) ^ _gmul(col[2], 3) ^ col[3])
                    ns.append(col[0] ^ col[1] ^ _gmul(col[2], 2) ^ _gmul(col[3], 3))
                    ns.append(_gmul(col[0], 3) ^ col[1] ^ col[2] ^ _gmul(col[3], 2))
                s = ns
        rk = []
        for c in range(4):
            rk.extend(w[r * 4 + c])
        s = [s[i] ^ rk[i] for i in range(16)]
    return bytes(s)


def _xor(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


def compute_opc(k, op):
    """OPc = E_K(OP) ⊕ OP  (3GPP TS 35.206)"""
    return _xor(aes128_encrypt(k, op), op)


# ----------------------------------------------------------------------------
# 自证向量
# ----------------------------------------------------------------------------
FIPS197 = {
    "key": "000102030405060708090a0b0c0d0e0f",
    "pt": "00112233445566778899aabbccddeeff",
    "ct": "69c4e0d86a7b0430d8cdb78070b4c55a",
}
TS35208 = {
    "k": "465b5ce8b199b49faa5f0a2ee238a6bc",
    "op": "cdc202d5123e20f62b6d676ac72cb318",
    "opc": "cd63cb71954a9f4e48a5994e37a02baf",
}


def selftest(verbose=True):
    ok = True

    ct = aes128_encrypt(bytes.fromhex(FIPS197["key"]), bytes.fromhex(FIPS197["pt"]))
    good = ct.hex() == FIPS197["ct"]
    ok = ok and good
    if verbose:
        print("[%s] AES-128 FIPS-197 向量: %s" % ("OK" if good else "FAIL", ct.hex()))
        if not good:
            print("       期望 %s" % FIPS197["ct"])

    opc = compute_opc(bytes.fromhex(TS35208["k"]), bytes.fromhex(TS35208["op"]))
    good2 = opc.hex() == TS35208["opc"]
    ok = ok and good2
    if verbose:
        print("[%s] OPc 3GPP TS 35.208 向量: %s" % ("OK" if good2 else "FAIL", opc.hex()))
        if not good2:
            print("       期望 %s" % TS35208["opc"])

    if verbose:
        print()
        print("结论: %s" % ("实现正确, 可以用它算 OPc/核对密钥" if ok else "实现有错, 别用它做判断"))
    return ok


# ----------------------------------------------------------------------------
# secrets / 配置 一致性检查
# ----------------------------------------------------------------------------
SECRETS_ID_RE = re.compile(r"^\s*eap-([0-9A-Za-z_@.\-]+)\s*\{")
KEY_RE = re.compile(r"^\s*secret\s*=\s*0x([0-9a-fA-F]+)\s*$")
EAP_ID_RE = re.compile(r"^\s*eap_id\s*=\s*(\S+)\s*$")
AUTH_RE = re.compile(r"^\s*auth\s*=\s*(eap-aka|eap-tls|eap-mschapv2)\s*$")


def parse_secrets(path):
    """返回 [{id, key_hex}]，看不懂的行忽略"""
    out = []
    cur = None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = SECRETS_ID_RE.match(line)
            if m:
                cur = {"id": m.group(1), "key_hex": None, "file": path}
                out.append(cur)
                continue
            if cur is None:
                continue
            m = KEY_RE.match(line)
            if m:
                cur["key_hex"] = m.group(1)
    return out


def parse_conns(path):
    out = []
    eap_id = None
    auth = None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = AUTH_RE.match(line)
            if m:
                auth = m.group(1)
            m = EAP_ID_RE.match(line)
            if m:
                eap_id = m.group(1)
    if auth or eap_id:
        out.append({"file": path, "auth": auth, "eap_id": eap_id})
    return out


def check_dir(d):
    problems = []
    notes = []
    sec_files = sorted(glob.glob(os.path.join(d, "*.secrets")))
    sec_files += sorted(glob.glob(os.path.join(d, "conf.d", "*secrets*.conf")))
    sec_files += sorted(glob.glob(os.path.join(d, "conf.d", "*.conf")))

    seen = set()
    akas = []
    users = []
    for path in sec_files:
        if path in seen or not os.path.isfile(path):
            continue
        seen.add(path)
        mode = oct(os.stat(path).st_mode & 0o777)
        # Windows 没有 POSIX 权限位, stat 永远报 666, 在 PC 上跑检查时跳过这一项
        if os.name != "nt" and mode not in ("0o600", "0o400"):
            problems.append("%s 权限是 %s, 应为 600(里面是长期密钥)" % (path, mode))
        for s in parse_secrets(path):
            if s["key_hex"] is None:
                # 可能是用户名/密码型 EAP 密钥, 只做记录
                users.append({"id": s["id"], "file": path})
                continue
            k = s["key_hex"]
            if len(k) == 32:
                notes.append("%s: id=%s, 只有 K(16B), OPc 全 0 —— 运营商真卡通常是 32 位 hex(K+OPc)"
                             % (path, s["id"]))
            elif len(k) == 64:
                akas.append({"id": s["id"], "file": path})
            else:
                problems.append("%s: id=%s 的 secret 长度 %d 个 hex, 只接受 32(K) 或 64(K+OPc)"
                                % (path, s["id"], len(k)))
            if s["id"] and not re.fullmatch(r"[0-9]{14,15}", s["id"]):
                notes.append("%s: id=%s 不是 14~16 位纯数字, AKA 的 IMSI 通常是这样" % (path, s["id"]))

    conns = []
    for path in sorted(glob.glob(os.path.join(d, "conf.d", "*.conf"))):
        conns.extend(parse_conns(path))

    aka_conn = [c for c in conns if c["auth"] == "eap-aka"]
    for c in aka_conn:
        eid = c["eap_id"]
        if not eid:
            problems.append("%s: auth=eap-aka 但没有 eap_id" % c["file"])
            continue
        if not any(a["id"] == eid for a in akas):
            problems.append("%s: eap_id=%s 在 secrets 里找不到同 id 的 K+OPc(名字必须逐字相同)"
                            % (c["file"], eid))
        else:
            notes.append("%s: eap_id=%s 与 secrets 对上了" % (os.path.basename(c["file"]), eid))

    return {"dir": d, "problems": problems, "notes": notes,
            "aka_secrets": akas, "user_secrets": users, "conns": conns}


def cmd_check(d, as_json):
    r = check_dir(d)
    if as_json:
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 1 if r["problems"] else 0
    print("扫描目录: %s" % r["dir"])
    print("  找到 EAP-AKA 的 K+OPc 条目: %d" % len(r["aka_secrets"]))
    for a in r["aka_secrets"]:
        print("    - id=%s (%s)" % (a["id"], a["file"]))
    print("  找到用户名/密码型 EAP 条目: %d" % len(r["user_secrets"]))
    for u in r["user_secrets"]:
        print("    - id=%s (%s)" % (u["id"], u["file"]))
    print("  找到 EAP 连接配置: %d" % len([c for c in r["conns"] if c["auth"]]))
    for c in r["conns"]:
        if c["auth"]:
            print("    - %s: auth=%s eap_id=%s" % (os.path.basename(c["file"]), c["auth"], c["eap_id"]))
    if r["notes"]:
        print()
        print("提示:")
        for n in r["notes"]:
            print("  [--] %s" % n)
    if r["problems"]:
        print()
        print("问题:")
        for p in r["problems"]:
            print("  [BAD] %s" % p)
        print()
        print("有问题就先修, 别急着 initiate: AKA 认证失败在日志里只显示 IKE_AUTH failed")
        return 1
    print()
    print("没发现问题")
    return 0


def cmd_gen(imsi, as_json):
    k = secrets.token_bytes(16)
    op = secrets.token_bytes(16)
    opc = compute_opc(k, op)
    imsi = imsi or "460001234567890"
    if not re.fullmatch(r"[0-9]{14,15}", imsi):
        print("IMSI 要是 14~16 位纯数字", file=sys.stderr)
        return 2
    out = {
        "imsi": imsi,
        "k": k.hex(),
        "op": op.hex(),
        "opc": opc.hex(),
        "install": ("sudo AUTH=eap-aka MODE=initiator EAP_ID=%s REMOTE_GW=<对端IP> "
                    "AKA_K=%s AKA_OPC=%s bash install-ipsec.sh") % (imsi, k.hex(), opc.hex()),
        "secrets": "secrets {\n    eap-%s {\n        id = %s\n        secret = 0x%s%s\n    }\n}"
                   % (imsi, imsi, k.hex(), opc.hex()),
    }
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    print("随机软 SIM 密钥(仅实验室用, 对端必须也按这套 K/OPc 配):")
    print("  IMSI : %s" % out["imsi"])
    print("  K    : %s" % out["k"])
    print("  OP   : %s   (运营商给的原值)" % out["op"])
    print("  OPc  : %s   (= E_K(OP) xor OP, 填给安装脚本用这个)" % out["opc"])
    print()
    print("直接建隧道:")
    print("  %s" % out["install"])
    print()
    print("或者手工写 secrets:")
    print(out["secrets"])
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="EAP-AKA 软 SIM 密钥自检/生成")
    ap.add_argument("--selftest", action="store_true", help="用公开向量自证实现")
    ap.add_argument("--opc", nargs=2, metavar=("K", "OP"), help="算 OPc")
    ap.add_argument("--gen", action="store_true", help="随机生成 K/OPc")
    ap.add_argument("--imsi", help="--gen 时用的 IMSI")
    ap.add_argument("--check", action="store_true", help="校验 secrets 与配置一致性")
    ap.add_argument("--dir", default="/etc/swanctl", help="--check 的目录, 默认 /etc/swanctl")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    a = ap.parse_args(argv)

    if a.selftest:
        return 0 if selftest() else 1
    if a.opc:
        try:
            k = bytes.fromhex(a.opc[0])
            op = bytes.fromhex(a.opc[1])
        except ValueError:
            print("K/OP 要 32 位十六进制", file=sys.stderr)
            return 2
        if len(k) != 16 or len(op) != 16:
            print("K/OP 各要 16 字节(32 位 hex)", file=sys.stderr)
            return 2
        v = compute_opc(k, op).hex()
        print(json.dumps({"k": a.opc[0].lower(), "op": a.opc[1].lower(), "opc": v}) if a.json else v)
        return 0
    if a.gen:
        return cmd_gen(a.imsi, a.json)
    if a.check:
        return cmd_check(a.dir, a.json)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
