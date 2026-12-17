#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网关公共层: 配置加载 / 日志 / SQLite 本地队列 / 共享状态

被 control_service / uplink_service / detect_service 共用。
设计目的: 三块服务解耦, 只通过「配置」和「本地队列」耦合 —— 这是企业级网关的分层思想。
"""
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading

_STATE_LOCK = threading.RLock()
DEFAULT_CONFIG = "/etc/gateway/config.yaml"
STATE_PATH = "/var/lib/gateway/state.json"
# MySQL 业务库的接线位置（队列仍在 storage.db_path 的 SQLite）
DB_ENV_FILE = "/etc/gateway/mysql.env"
SPOOL_DIR = "/var/lib/gateway/spool"
BACKUP_DIR = "/etc/gateway/backups"

# 告警三级：1 低（蓝）/ 2 中（黄）/ 3 高（红）。
# 注意与 alerts.level 区分：level 是控制等级（1 报警 / 2 停机），severity 是展示分级。
SEVERITY_NAMES = {1: "low", 2: "medium", 3: "high"}
SEVERITY_LABELS = {1: "低", 2: "中", 3: "高"}
SEVERITY_INT = {"low": 1, "medium": 2, "high": 3, "1": 1, "2": 2, "3": 3}


def severity_int(value, default=2):
    """把 low/medium/high、1/2/3、L1/L2/L3 统一成 1..3；非法值回退 default。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value in (1, 2, 3) else default
    text = str(value or "").strip().lower()
    if text in SEVERITY_INT:
        return SEVERITY_INT[text]
    legacy = {"l1": 1, "l2": 2, "l3": 3}
    return legacy.get(text, default)


def severity_name(value, default=2):
    return SEVERITY_NAMES.get(severity_int(value, default), "medium")


def load_config(path=None):
    """读配置。优先 PyYAML; 没装 PyYAML 时允许把配置写成 JSON。"""
    path = path or os.environ.get("GATEWAY_CONFIG", DEFAULT_CONFIG)
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    try:
        import yaml
    except ImportError:
        try:
            return json.loads(text)
        except ValueError:
            raise RuntimeError("缺少 PyYAML, 无法解析 YAML 配置。请先: "
                               "pip3 install -i https://pypi.tuna.tsinghua.edu.cn/simple pyyaml")
    return yaml.safe_load(text)


def get_logger(name):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] " + name + ": %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    return logging.getLogger(name)


class EventQueue:
    """本地持久化队列 —— 断网续传的核心。

    生产方(control / detect) enqueue 事件;
    消费方(uplink) fetch 一批, MQTT 发布成功后才 ack 删除。
    网络断了事件留在 SQLite 里, 恢复后自动补传。
    """

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS events (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        ts      TEXT NOT NULL,
        topic   TEXT NOT NULL,
        payload TEXT NOT NULL
    );
    """

    def __init__(self, cfg):
        db_path = cfg["storage"]["db_path"]
        self.max_rows = int(cfg["storage"].get("max_rows", 50000))
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # paho 的消息回调在独立线程里 enqueue，与 uplink 主线程共用连接；
        # sqlite3 默认禁止跨线程，这里放开并用锁串行化。
        self.conn = sqlite3.connect(db_path, timeout=15, check_same_thread=False)
        self._lock = threading.RLock()
        self._dropped = 0
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute(self.SCHEMA)
        self.conn.commit()

    def enqueue(self, topic, payload):
        import time
        ts = time.strftime("%Y-%m-%dT%H:%M:%S")
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO events(ts, topic, payload) VALUES(?,?,?)",
                (ts, topic, json.dumps(payload, ensure_ascii=False)),
            )
            self.conn.commit()
            self._prune()
            return cur.lastrowid

    def _prune(self):
        """超过上限时先淘汰最老遥测，尽量保留 /detect 事件。"""
        (n,) = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()
        over = n - self.max_rows
        if over <= 0:
            return 0
        cur = self.conn.execute(
            "DELETE FROM events WHERE id IN "
            "(SELECT id FROM events WHERE topic NOT LIKE '%/detect' "
            " ORDER BY id LIMIT ?)",
            (over,),
        )
        dropped = max(0, int(cur.rowcount or 0))
        if dropped < over:
            (left,) = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()
            extra = max(0, left - self.max_rows)
            if extra:
                cur = self.conn.execute(
                    "DELETE FROM events WHERE id IN "
                    "(SELECT id FROM events ORDER BY id LIMIT ?)",
                    (extra,),
                )
                dropped += max(0, int(cur.rowcount or 0))
        self.conn.commit()
        self._dropped += dropped
        if dropped:
            logging.getLogger("queue").warning(
                "队列超过上限 %s，已丢弃最老事件 %s 条（优先保留 detect）",
                self.max_rows, dropped)
        return dropped

    def stats(self):
        with self._lock:
            n = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            return {"rows": int(n), "max_rows": int(self.max_rows),
                    "percent": round(float(n) * 100.0 / max(1, self.max_rows), 1),
                    "dropped": int(self._dropped)}

    def fetch(self, limit=50):
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, ts, topic, payload FROM events ORDER BY id LIMIT ?",
                (limit,),
            ).fetchall()
        return [{"id": r[0], "ts": r[1], "topic": r[2], "payload": r[3]} for r in rows]

    def ack(self, ids):
        if not ids:
            return
        q = ",".join("?" * len(ids))
        with self._lock:
            self.conn.execute("DELETE FROM events WHERE id IN (%s)" % q, ids)
            self.conn.commit()

    def size(self):
        with self._lock:
            return self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    def close(self):
        with self._lock:
            self.conn.close()


def read_state(path=STATE_PATH):
    """读跨服务共享状态(detect 写 NG 连击数, control 读)。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def write_state(data, path=STATE_PATH):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


try:
    import fcntl
except ImportError:          # Windows 开发机用 msvcrt，两边都真正加排它锁
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None


def _lock_file(fh):
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    elif msvcrt is not None:
        if os.fstat(fh.fileno()).st_size == 0:
            fh.write("\0")
            fh.flush()
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)


def _unlock_file(fh):
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def update_state(mutator, path=STATE_PATH):
    """加锁读改写 state.json，避免 control / detect / mqtt-ingest 并发丢字段。

    mutator(state) 原地修改；返回 None 或替换后的 dict 都支持。
    """
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    lock_path = path + ".lock"
    # 进程内先用 RLock 串行化：Windows msvcrt 对同进程的同一字节再加锁会
    # 报 EDEADLK；跨进程仍由 flock/msvcrt 文件锁保护。
    with _STATE_LOCK:
        with open(lock_path, "a+", encoding="utf-8") as lock:
            _lock_file(lock)
            try:
                data = read_state(path)
                if not isinstance(data, dict):
                    data = {}
                result = mutator(data)
                if result is not None:
                    data = result
                write_state(data, path)
                return data
            finally:
                _unlock_file(lock)

# ============================================================
# IPsec 隧道状态读取 (阶段 4 新增)
#
# 设计: 网关不自己实现 IPsec, 只「问」strongSwan 现在隧道通不通,
#       然后把结论塞进 telemetry 一起上云。这样云端能一眼看出
#       某台网关的隧道是 up 还是 down。
#
# 关键点: 命令写在配置里(config.vpn.status_cmd), 不硬编码。
#         这样 strongSwan 版本变了、或者换成别的实现,
#         只改配置不改代码 —— 这是网关抽象层的价值。
# ============================================================

DEFAULT_VPN_STATUS_CMD = "swanctl --list-sas"

# swanctl --list-sas 的文本输出里, 这几种行是有信息量的:
#   gateway-net: #1, ESTABLISHED, IKEv2, ...       <- IKE SA 状态行(顶格)
#     net-net: #1, reqid 1, INSTALLED, TUNNEL,...  <- CHILD SA 状态行(缩进)
#     in  c1a2b3c4,  12345 bytes,  10 packets      <- 隧道流量
_IKE_RE = re.compile(r"^(\S+):\s*#(\d+),\s*([A-Z_]+)", re.M)
_CHILD_RE = re.compile(r"^\s+(\S+):\s*#(\d+),\s*[^\n]*?\b(INSTALLED|INSTALLING|REKEYED)\b", re.M)
_BYTES_IN_RE = re.compile(r"^\s+in\s+\S+,\s*(\d+)\s+bytes", re.M)
_BYTES_OUT_RE = re.compile(r"^\s+out\s+\S+,\s*(\d+)\s+bytes", re.M)


def _vpn_empty(state="down"):
    return {"state": state, "sas": 0, "established": 0,
            "children": 0, "bytes_in": 0, "bytes_out": 0}


def parse_vpn_sas(text):
    """把 swanctl --list-sas 的输出解析成结构化状态。

    纯函数(不碰系统), 所以能在本机单元测试里跑:
      没有 SA            -> down
      有 IKE 且已建立+有子 SA -> up
      有 IKE 但没子 SA     -> establishing
      有 IKE 但没建立      -> connecting
    """
    text = text or ""
    ike = _IKE_RE.findall(text)
    children = [c for c in _CHILD_RE.findall(text) if c[2] == "INSTALLED"]
    established = sum(1 for _n, _i, st in ike if st == "ESTABLISHED")
    res = {
        "state": "down",
        "sas": len(ike),
        "established": established,
        "children": len(children),
        "bytes_in": sum(int(x) for x in _BYTES_IN_RE.findall(text)),
        "bytes_out": sum(int(x) for x in _BYTES_OUT_RE.findall(text)),
    }
    if not ike:
        return res
    if established and children:
        res["state"] = "up"
    elif established:
        res["state"] = "establishing"
    else:
        res["state"] = "connecting"
    return res


def _run_status_cmd(cmd, timeout=2.0):
    """跑状态命令。任何异常都吞掉 —— 取不到状态不能让服务崩。"""
    try:
        p = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace")
    except Exception:
        return None, ""


def read_vpn_status(cfg, exec_fn=None):
    """读 IPsec 隧道状态。

    返回 dict: {state, sas, established, children, bytes_in, bytes_out}
    state 取值: disabled / unknown / down / connecting / establishing / up

    exec_fn 只是为了可测: 测试里传一个假函数, 不用真的装 strongSwan。
    """
    vpn = (cfg or {}).get("vpn") or {}
    if not vpn.get("enabled", False):
        return _vpn_empty("disabled")

    cmd = vpn.get("status_cmd") or DEFAULT_VPN_STATUS_CMD
    try:
        timeout = float(vpn.get("status_timeout", 2.0))
    except (TypeError, ValueError):
        timeout = 2.0

    fn = exec_fn or _run_status_cmd
    try:
        rc, out = fn(cmd, timeout)
    except TypeError:      # 测试里可能写成单参函数
        rc, out = fn(cmd)
    except Exception:
        return _vpn_empty("unknown")

    if rc is None or rc != 0:
        return _vpn_empty("unknown")
    return parse_vpn_sas(out)



# ---------------- 镜像身份(出厂身份证) ----------------
DEFAULT_RELEASE_FILE = "/etc/gateway/image-release"


def parse_image_release(text):
    """解析 key=value 形式的 image-release。纯函数, 方便单测。

    - 忽略空行与 # 注释
    - 只按第一个 '=' 切分(value 里允许出现 '=')
    - 值两端空白与引号都去掉
    """
    info = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if not k:
            continue
        info[k] = v.strip().strip('"').strip("'")
    return info


def read_image_release(path=None):
    """读 image-release。读不到就返回 {} —— 老镜像/没打标签的机器照常跑。"""
    p = path or DEFAULT_RELEASE_FILE
    try:
        with open(p, "r", encoding="utf-8") as f:
            return parse_image_release(f.read())
    except (IOError, OSError):
        return {}


APP_VERSION = "1.3.2"
APP_VERSION_FILE = "/opt/gateway/VERSION"


def app_version(path=None):
    """当前运行版本：优先 /opt/gateway/VERSION（镜像/OTA 写入），本地开发回退 APP_VERSION。"""
    try:
        with open(path or APP_VERSION_FILE, "r", encoding="utf-8") as f:
            text = f.read().strip()
    except (IOError, OSError):
        text = ""
    if text:
        return text.splitlines()[0].strip()
    return APP_VERSION


def image_snapshot(cfg):
    """telemetry 里要带的镜像信息。image.report=false 时返回 None。"""
    img = (cfg or {}).get("image") or {}
    if not img.get("report", True):
        return None
    info = read_image_release(img.get("release_file") or DEFAULT_RELEASE_FILE)
    return info or None
