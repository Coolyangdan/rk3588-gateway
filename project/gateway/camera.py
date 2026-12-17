#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V4L2 相机采集与实时预览辅助。

板端 IMX415 的 ISP 出图口是 /dev/video-camera0，NV12 格式。这里用
v4l2-ctl 取原始 NV12 流，再转成 OpenCV BGR，避免依赖 OpenCV 的
V4L2/GStreamer 编译选项。

只做单路相机；图片投递模式仍由 detect_service 的 image_loop 负责。
"""
import json
import os
import select
import shutil
import subprocess
import time

FRAME_TIMEOUT = 3.0
FRAME_INTERVAL = 0.10         # 预览按采集帧率写 /run（约 8 fps）
RUNTIME_DIR = "/run/gateway"
CAMERA_FRAME_NAME = "camera_latest.jpg"
CAMERA_STATE_NAME = "camera_state.json"


class CameraError(Exception):
    pass


class CameraTimeout(CameraError):
    pass


def runtime_dir():
    return os.environ.get("GATEWAY_RUNTIME_DIR") or RUNTIME_DIR


def camera_frame_path():
    return os.path.join(runtime_dir(), CAMERA_FRAME_NAME)


def camera_state_path():
    return os.path.join(runtime_dir(), CAMERA_STATE_NAME)


def ensure_runtime_dir():
    path = runtime_dir()
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise CameraError("创建相机运行目录失败: %s" % exc)
    return path


def write_atomic(path, data):
    """先写同目录临时文件再 replace，读端永远看不到半张图/半个 JSON。"""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def write_camera_state(state):
    try:
        payload = json.dumps(state, ensure_ascii=False, sort_keys=True).encode("utf-8")
        write_atomic(camera_state_path(), payload)
    except (OSError, ValueError) as exc:
        raise CameraError("写相机状态失败: %s" % exc)


def read_camera_state():
    try:
        with open(camera_state_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def frame_fresh(path=None, max_age=10.0, now=None):
    path = path or camera_frame_path()
    try:
        age = (time.time() if now is None else now) - os.path.getmtime(path)
    except OSError:
        return False
    return age <= max_age


def sample_due(now, last, interval):
    try:
        interval = float(interval)
    except (TypeError, ValueError):
        interval = 2.0
    return bool(last <= 0 or (now - last) >= max(0.1, interval))


AE_TARGET_LUMA = 90.0
AE_DEADBAND = 8.0
AE_INTERVAL = 0.5
AE_SUBDEV_ROOT = "/sys/class/video4linux"
AE_CONTROL_NAMES = ("exposure", "analogue_gain")
AE_FALLBACK_RANGES = {
    "exposure": (4, 2242),
    "analogue_gain": (0, 240),
}
AE_FALLBACK_VALUES = {"exposure": 2242, "analogue_gain": 0}


def discover_sensor_subdev(root=AE_SUBDEV_ROOT, dev_root="/dev"):
    """按 sysfs 名称发现 IMX415 的 v4l-subdev 控制节点。"""
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return None
    for name in names:
        if not name.startswith("v4l-subdev"):
            continue
        try:
            with open(os.path.join(root, name, "name"), "r", encoding="utf-8") as f:
                sensor = f.read().strip()
        except OSError:
            continue
        if "imx415" not in sensor.lower():
            continue
        device = os.path.join(dev_root, name)
        if not os.path.exists(device):
            continue
        return {"device": device, "name": sensor, "sysfs": name}
    return None


def parse_v4l2_controls(text):
    """解析 `v4l2-ctl --list-ctrls` 的 exposure/analogue_gain 范围与当前值。"""
    found = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if not parts or parts[0] not in AE_CONTROL_NAMES:
            continue
        try:
            lo = int(line.split("min=", 1)[1].split()[0])
            hi = int(line.split("max=", 1)[1].split()[0])
        except (IndexError, ValueError):
            continue
        value = None
        if "value=" in line:
            try:
                value = int(line.split("value=", 1)[1].split()[0])
            except (IndexError, ValueError):
                value = None
        if value is None and "default=" in line:
            try:
                value = int(line.split("default=", 1)[1].split()[0])
            except (IndexError, ValueError):
                value = None
        found[parts[0]] = {"min": lo, "max": hi, "value": value}
    return found


def parse_v4l2_get(text):
    """解析 `v4l2-ctl --get-ctrl` 的 `exposure: 2242` / `name=value` 输出。"""
    found = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        for sep in (":", "="):
            if sep in line:
                name, value = line.split(sep, 1)
                name = name.strip().split()[-1] if name.strip() else ""
                if name not in AE_CONTROL_NAMES:
                    continue
                try:
                    found[name] = int(value.strip().split()[0])
                except (IndexError, ValueError):
                    pass
                break
    return found


def frame_luma(frame):
    """原始 BGR 帧平均亮度（0~255）；采样降尺寸计算，异常返回 None。"""
    try:
        import numpy as np
    except ImportError:
        return None
    if frame is None:
        return None
    try:
        arr = frame
        h, w = arr.shape[:2]
        if h <= 0 or w <= 0:
            return None
        if w > 160:
            step = max(1, int(w / 160))
            arr = arr[::max(1, step // 2), ::step]
        arr = arr.astype(np.float32)
        luma = 0.114 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.299 * arr[:, :, 2]
        return float(luma.mean())
    except Exception:  # noqa: BLE001
        return None


class AutoExposure(object):
    """IMX415 用户态自动曝光/增益：只通过 subdev 控制，不干扰 v4l2-ctl 取流。"""

    def __init__(self, enabled=True, runner=None, subdev_root=AE_SUBDEV_ROOT,
                 dev_root="/dev", target=AE_TARGET_LUMA, deadband=AE_DEADBAND,
                 interval=AE_INTERVAL, now=None):
        self.enabled = bool(enabled)
        self._runner = runner or self._default_run
        self.subdev_root = subdev_root
        self.dev_root = dev_root
        self.target = float(target)
        self.deadband = float(deadband)
        self.interval = float(interval)
        self._clock = now or time.monotonic
        self.subdev = None
        self.exposure = None
        self.gain = None
        self.ranges = dict(AE_FALLBACK_RANGES)
        self.available = False
        self.error = ""
        self.last_luma = None
        self.last_ts = 0.0

    @staticmethod
    def _default_run(cmd):
        exe = shutil.which("v4l2-ctl") or "/usr/bin/v4l2-ctl"
        return subprocess.run([exe] + list(cmd), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True,
                              timeout=2.0)

    def _run(self, *cmd):
        try:
            argv = []
            for part in cmd:
                if isinstance(part, (list, tuple)):
                    argv.extend(part)
                else:
                    argv.append(part)
            res = self._runner(argv)
            return int(getattr(res, "returncode", 1)), (
                getattr(res, "stdout", "") or "") + (getattr(res, "stderr", "") or "")
        except Exception as exc:  # noqa: BLE001
            return 1, str(exc)

    def setup(self):
        """发现 subdev、读取控件范围和初值；不可用时保持禁用，不抛异常。"""
        self.available = False
        self.error = ""
        if not self.enabled:
            return False
        found = discover_sensor_subdev(self.subdev_root, self.dev_root)
        if not found:
            self.error = "未发现 IMX415 subdev"
            return False
        self.subdev = found["device"]
        rc, out = self._run(["-d", self.subdev, "--list-ctrls"])
        controls = parse_v4l2_controls(out) if rc == 0 else {}
        missing = [name for name in AE_CONTROL_NAMES if name not in controls]
        if missing:
            # 控件列表不可用或缺少字段时，用常量范围兜底，并尝试读取当前值。
            _, got = self._run(["-d", self.subdev,
                                "--get-ctrl=exposure,analogue_gain"])
            values = parse_v4l2_get(got)
            for name in missing:
                lo, hi = AE_FALLBACK_RANGES[name]
                controls[name] = {"min": lo, "max": hi,
                                  "value": values.get(name, AE_FALLBACK_VALUES[name])}
        for name in AE_CONTROL_NAMES:
            item = controls[name]
            if item["min"] > item["max"]:
                self.error = "相机控件范围异常: %s" % name
                return False
            item.setdefault("value", None)
        exp = controls["exposure"]
        gain = controls["analogue_gain"]
        self.ranges = {
            "exposure": (exp["min"], exp["max"]),
            "analogue_gain": (gain["min"], gain["max"]),
        }
        self.exposure = exp["value"] if exp["value"] is not None else exp["max"]
        self.gain = gain["value"] if gain["value"] is not None else gain["min"]
        self.exposure = max(exp["min"], min(exp["max"], self.exposure))
        self.gain = max(gain["min"], min(gain["max"], self.gain))
        self.available = True
        return True

    def _clamp(self, name, value):
        lo, hi = self.ranges[name]
        return max(lo, min(hi, int(round(value))))

    def _apply(self, exposure, gain):
        exposure = self._clamp("exposure", exposure)
        gain = self._clamp("analogue_gain", gain)
        if exposure == self.exposure and gain == self.gain:
            return True
        rc, out = self._run(["-d", self.subdev,
                             "--set-ctrl=exposure=%d,analogue_gain=%d" % (exposure, gain)])
        if rc != 0:
            self.available = False
            self.error = "设置曝光/增益失败: %s" % out.strip()[:120]
            return False
        self.exposure, self.gain = exposure, gain
        return True

    def update(self, frame, now=None):
        """按当前画面亮度调曝光/增益；返回状态快照，失败只记录并禁用。"""
        if not self.enabled or not self.available:
            return self.snapshot()
        ts = float(self._clock() if now is None else now)
        luma = frame_luma(frame)
        if luma is None:
            return self.snapshot()
        self.last_luma = luma
        if self.last_ts and (ts - self.last_ts) < self.interval:
            return self.snapshot()
        self.last_ts = ts
        exp_min, exp_max = self.ranges["exposure"]
        gain_min, gain_max = self.ranges["analogue_gain"]
        exp, gain = self.exposure, self.gain
        if luma < self.target - self.deadband:
            delta = self.target - luma
            if exp < exp_max:
                ratio = min(2.0, self.target / max(luma, 1.0))
                new_exp = max(exp + 1, int(round(exp * ratio)))
                exp = self._clamp("exposure", new_exp)
            elif gain < gain_max:
                step = max(1, min(32, int(round(delta * 0.5))))
                gain = self._clamp("analogue_gain", gain + step)
        elif luma > self.target + self.deadband:
            delta = luma - self.target
            if gain > gain_min:
                step = max(1, min(32, int(round(delta * 0.5))))
                gain = self._clamp("analogue_gain", gain - step)
            elif exp > exp_min:
                ratio = max(0.5, self.target / max(luma, 1.0))
                exp = self._clamp("exposure", exp * ratio)
        self._apply(exp, gain)
        return self.snapshot()

    def snapshot(self):
        return {
            "ae_enabled": bool(self.enabled and self.available),
            "ae_exposure": self.exposure,
            "ae_gain": self.gain,
            "ae_luma": round(self.last_luma, 1) if self.last_luma is not None else None,
            "ae_subdev": self.subdev,
            "ae_error": self.error,
        }


COLOR_SAMPLE_WIDTH = 160
COLOR_SMOOTH_ALPHA = 0.2
COLOR_TARGET_LUMA = 220.0


def normalize_rotate(value):
    """预览旋转角度（顺时针 0/90/180/270）；非法值按板端安装方向回退 270。"""
    try:
        deg = int(value) % 360
    except (TypeError, ValueError):
        return 270
    return deg if deg in (0, 90, 180, 270) else 270


def rotate_image(frame, degrees=0):
    """按顺时针角度旋转 BGR 图像，返回新数组；0° 也返回副本。"""
    import cv2
    deg = normalize_rotate(degrees)
    if deg == 0:
        return frame.copy()
    codes = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180,
             270: cv2.ROTATE_90_COUNTERCLOCKWISE}
    return cv2.rotate(frame, codes[deg])


def rotate_box(box, degrees, width, height):
    """把原始帧坐标框变换到顺时针旋转后的坐标。"""
    x1, y1, x2, y2 = [int(v) for v in box]
    x1, x2 = sorted((max(0, min(width, x1)), max(0, min(width, x2))))
    y1, y2 = sorted((max(0, min(height, y1)), max(0, min(height, y2))))
    deg = normalize_rotate(degrees)
    if deg == 90:
        return [height - y2, x1, height - y1, x2]
    if deg == 180:
        return [width - x2, height - y2, width - x1, height - y1]
    if deg == 270:
        return [y1, width - x2, y2, width - x1]
    return [x1, y1, x2, y2]


def rotate_result(result, degrees, width, height):
    """旋转检测结果中的坐标框与画幅尺寸；不修改入参。"""
    deg = normalize_rotate(degrees)
    dets = []
    for item in (result or {}).get("detections") or []:
        copied = dict(item)
        try:
            copied["box"] = rotate_box(item["box"], deg, width, height)
        except (KeyError, TypeError, ValueError):
            continue
        dets.append(copied)
    if deg in (90, 270):
        new_w, new_h = height, width
    else:
        new_w, new_h = width, height
    return {"width": new_w, "height": new_h, "detections": dets}


def mirror_image(frame):
    """水平翻转 BGR 图像，返回新数组；不修改入参。"""
    import cv2
    return cv2.flip(frame, 1)


def mirror_box(box, width, height):
    """把显示画面中的框做水平镜像（x 坐标按显示宽度映射）。"""
    x1, y1, x2, y2 = [int(v) for v in box]
    x1, x2 = sorted((max(0, min(width, x1)), max(0, min(width, x2))))
    y1, y2 = sorted((max(0, min(height, y1)), max(0, min(height, y2))))
    return [width - x2, y1, width - x1, y2]


def mirror_result(result, width, height):
    """把检测结果中的坐标框做水平镜像；不修改入参。"""
    dets = []
    for item in (result or {}).get("detections") or []:
        copied = dict(item)
        try:
            copied["box"] = mirror_box(item["box"], width, height)
        except (KeyError, TypeError, ValueError):
            continue
        dets.append(copied)
    return {"width": width, "height": height, "detections": dets}


def new_balance_state():
    return {"ready": False, "r": 1.0, "g": 1.0, "b": 1.0}


def compute_color_gains(frame):
    """白点法 AWB + 亮度提升，返回 BGR 通道增益；异常帧返回 None。"""
    import cv2
    import numpy as np
    h, w = frame.shape[:2]
    if h <= 0 or w <= 0:
        return None
    if w > COLOR_SAMPLE_WIDTH:
        sw = COLOR_SAMPLE_WIDTH
        sh = max(1, int(round(h * sw / float(w))))
        sample = cv2.resize(frame, (sw, sh), interpolation=cv2.INTER_AREA)
    else:
        sample = frame
    arr = sample.astype(np.float32)
    b, g, r = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    luma = 0.114 * b + 0.587 * g + 0.299 * r
    p95 = float(np.percentile(luma, 95))
    if p95 < 2.0:
        return None
    # 逐通道高点分位作为白点，避免绿色饱和度高的场景里按亮度取 mask
    # 只修正最亮区域而整体仍然偏绿；90 分位比 99 分位更不易被过曝灯光拉平。
    mean_b = float(np.percentile(b, 90))
    mean_g = float(np.percentile(g, 90))
    mean_r = float(np.percentile(r, 90))
    if mean_g < 2.0 or mean_r < 2.0 or mean_b < 2.0:
        return None

    def _clamp(v, lo, hi):
        return max(lo, min(hi, v))

    wb_r = _clamp(mean_g / mean_r, 0.5, 3.0)
    wb_b = _clamp(mean_g / mean_b, 0.5, 3.0)
    corrected = 0.114 * (b * wb_b) + 0.587 * g + 0.299 * (r * wb_r)
    p95_after = float(np.percentile(corrected, 95))
    scale = _clamp(COLOR_TARGET_LUMA / max(p95_after, 1.0), 0.85, 3.0)
    return (
        _clamp(wb_b * scale, 0.4, 4.0),
        _clamp(scale, 0.4, 4.0),
        _clamp(wb_r * scale, 0.4, 4.0),
    )


def correct_preview_color(frame, balance=None, alpha=COLOR_SMOOTH_ALPHA):
    """预览专用软件白平衡/亮度；返回新 BGR 图像，不修改入参。"""
    import cv2
    import numpy as np
    state = balance if balance is not None else new_balance_state()
    try:
        gains = compute_color_gains(frame)
    except Exception:  # noqa: BLE001
        gains = None
    if gains is None:
        return frame.copy()
    if not state.get("ready"):
        state["b"], state["g"], state["r"] = gains
        state["ready"] = True
    else:
        for key, val in zip(("b", "g", "r"), gains):
            state[key] = state.get(key, 1.0) * (1.0 - alpha) + val * alpha
    out = np.empty_like(frame)
    for c, key in enumerate(("b", "g", "r")):
        lut = np.clip(np.arange(256, dtype=np.float32) * state[key], 0, 255).astype(np.uint8)
        out[:, :, c] = cv2.LUT(frame[:, :, c], lut)
    return out


def preview_jpeg(detector, frame, result, quality=80, rotate=0,
                 color_fix=True, balance=None, mirror=False):
    """旋转/色彩修正/镜像后画框并编码为 JPEG；失败抛 CameraError，由调用方保留上一帧。"""
    try:
        import cv2
    except ImportError as exc:
        raise CameraError("缺少 cv2，无法生成预览: %s" % exc)
    try:
        height, width = frame.shape[:2]
        display = rotate_image(frame, rotate)
        if color_fix:
            display = correct_preview_color(display, balance)
        if mirror:
            display = mirror_image(display)
        if detector is None:
            annotated = display
        else:
            shown = rotate_result(result or {}, rotate, width, height)
            if mirror:
                shown = mirror_result(shown, shown["width"], shown["height"])
            annotated = detector.draw(display, shown)
        ok, buf = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        if not ok:
            raise CameraError("JPEG 编码失败")
        return buf.tobytes()
    except CameraError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CameraError("生成预览失败: %s" % exc)


class CameraSpec(object):
    """相机参数校验；与 config_schema 的 camera_* 字段保持一致。"""

    def __init__(self, device, width=1280, height=720, fps=8.0):
        self.device = str(device or "").strip()
        if not self.device.startswith("/dev/video"):
            raise CameraError("相机设备必须以 /dev/video 开头: %s" % (self.device or "(空)"))
        try:
            self.width = int(width)
            self.height = int(height)
            self.fps = float(fps)
        except (TypeError, ValueError):
            raise CameraError("相机宽高/帧率必须是数字")
        if not (640 <= self.width <= 1920):
            raise CameraError("相机宽度需在 640~1920 之间")
        if not (480 <= self.height <= 1080):
            raise CameraError("相机高度需在 480~1080 之间")
        if not (1.0 <= self.fps <= 15.0):
            raise CameraError("相机帧率需在 1~15 之间")

    @property
    def frame_bytes(self):
        return self.width * self.height * 3 // 2

    def command(self):
        exe = shutil.which("v4l2-ctl") or "/usr/bin/v4l2-ctl"
        return [
            exe, "-d", self.device,
            "--set-fmt-video=width=%d,height=%d,pixelformat=NV12" % (self.width, self.height),
            "--stream-mmap=2", "--stream-count=1000000", "--stream-to=-",
        ]

    def __repr__(self):
        return "CameraSpec(%s %dx%d @%.1ffps)" % (
            self.device, self.width, self.height, self.fps)


class V4L2Camera(object):
    """v4l2-ctl 原始 NV12 流读取器；每次 read() 返回一帧 BGR。"""

    def __init__(self, spec, timeout=FRAME_TIMEOUT, popen=None):
        self.spec = spec
        self.timeout = float(timeout)
        self._popen = popen or subprocess.Popen
        self.proc = None
        self.fd = None

    def open(self):
        if self.proc is not None:
            return
        try:
            self.proc = self._popen(self.spec.command(), stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, bufsize=0)
        except OSError as exc:
            raise CameraError("启动 v4l2-ctl 失败: %s" % exc)
        if not self.proc or not self.proc.stdout:
            raise CameraError("v4l2-ctl 没有输出管道")
        self.fd = self.proc.stdout.fileno()

    def _read_exact(self, size):
        buf = bytearray()
        deadline = time.time() + self.timeout
        while len(buf) < size:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise CameraTimeout("读取相机帧超时")
            try:
                ready, _, _ = select.select([self.fd], [], [], remaining)
            except (OSError, ValueError) as exc:
                raise CameraError("读取相机帧失败: %s" % exc)
            if not ready:
                raise CameraTimeout("读取相机帧超时")
            try:
                chunk = os.read(self.fd, min(65536, size - len(buf)))
            except OSError as exc:
                raise CameraError("读取相机帧失败: %s" % exc)
            if not chunk:
                code = None
                try:
                    code = self.proc.poll()
                except Exception:  # noqa: BLE001
                    pass
                raise CameraError("v4l2-ctl 已退出(code=%s)，可能是设备/格式不支持" % code)
            buf.extend(chunk)
        return bytes(buf)

    def read(self):
        if self.proc is None:
            self.open()
        data = self._read_exact(self.spec.frame_bytes)
        try:
            import numpy as np
            import cv2
        except ImportError as exc:
            raise CameraError("缺少 numpy/cv2，无法解码相机帧: %s" % exc)
        raw = np.frombuffer(data, dtype=np.uint8)
        try:
            nv12 = raw.reshape((self.spec.height * 3 // 2, self.spec.width))
            return cv2.cvtColor(nv12, cv2.COLOR_YUV2BGR_NV12)
        except Exception as exc:  # noqa: BLE001
            raise CameraError("NV12 转 BGR 失败: %s" % exc)

    def close(self):
        proc, self.proc, self.fd = self.proc, None, None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def state_for_ok(spec, **extra):
    data = {
        "ok": True,
        "device": spec.device,
        "width": spec.width,
        "height": spec.height,
        "fps": spec.fps,
        "error": "",
        "updated_ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    data.update(extra)
    return data


def state_for_error(message, **extra):
    data = {
        "ok": False,
        "error": str(message or "相机不可用"),
        "updated_ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    data.update(extra)
    return data
