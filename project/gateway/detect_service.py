#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gateway-detect —— AI 检测服务(OK/NG)

两种输入：
  image  : 扫描待检测目录 -> NPU 推理 -> 画框图存盘 + 事件入队 -> 原图归档
  camera : V4L2 实时取流 -> NPU 推理 -> 实时画框预览 + 按间隔落状态/入队

同时维护「连续 NG 次数」到共享状态, 供 gateway-control 做连锁停机。
"""
import glob
import json
import os
import shutil
import sys
import threading
import time

sys.path.insert(0, "/opt/gateway")
from common import load_config, get_logger, EventQueue, update_state
from camera import (AutoExposure, CameraError, CameraSpec, V4L2Camera, camera_frame_path,
                    new_balance_state, normalize_rotate, preview_jpeg,
                    sample_due, state_for_error, state_for_ok, write_atomic,
                    write_camera_state)

log = get_logger("detect")
cfg = load_config()
D = cfg["detect"]
queue = EventQueue(cfg)
TOPIC = cfg["mqtt"]["topic_prefix"] + "/detect"
DEVICE_ID = cfg["gateway"]["device_id"]
SITE = cfg["gateway"].get("site")
EXTS = ("jpg", "jpeg", "png", "bmp")

# 预览写 /run 的频率：按采集帧率尽量每帧写，页面轮询读取最新帧。
PREVIEW_INTERVAL = 0.10
STATE_INTERVAL = 0.25
RESULT_MAX_AGE = 2.0


class _InferWorker(object):
    """单槽最新帧推理线程：只处理最新帧，不排队；预览主循环不被推理阻塞。"""

    def __init__(self, det):
        self.det = det
        self._cond = threading.Condition()
        self._seq = 0
        self._frame = None
        self._frame_ts = 0.0
        self._done_seq = 0
        self._result = None
        self._infer_ms = None
        self._result_ts = 0.0
        self._error = None
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="detect-infer", daemon=True)
        self._thread.start()

    def submit(self, seq, frame):
        with self._cond:
            self._seq = seq
            self._frame = frame
            self._frame_ts = time.time()
            self._cond.notify()

    def snapshot(self):
        with self._cond:
            return (self._done_seq, self._result, self._infer_ms,
                    self._result_ts, self._error)

    def close(self):
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _run(self):
        last_log = 0.0
        while True:
            with self._cond:
                while not self._stop and self._seq == self._done_seq:
                    self._cond.wait(0.5)
                if self._stop:
                    return
                seq = self._seq
                frame = self._frame
                frame_ts = self._frame_ts
            t0 = time.time()
            try:
                result = self.det.detect_array(frame)
                infer_ms = (time.time() - t0) * 1000.0
                with self._cond:
                    self._done_seq = seq
                    self._result = result
                    self._infer_ms = infer_ms
                    self._result_ts = frame_ts
                    self._error = None
            except Exception as exc:  # noqa: BLE001
                now = time.time()
                if now - last_log >= 5.0:
                    log.error("相机推理失败: %s", exc)
                    last_log = now
                with self._cond:
                    self._done_seq = seq
                    self._result = None
                    self._infer_ms = None
                    self._result_ts = frame_ts
                    self._error = "推理失败: %s" % exc


def scan():
    """列出待检测图片(大小写扩展名都覆盖)"""
    files = []
    for e in EXTS:
        for pat in ("*.%s" % e, "*.%s" % e.upper()):
            files.extend(glob.glob(os.path.join(D["image_dir"], pat)))
    return sorted(set(files))


def _iso_now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def publish_result(result, image=None, source="image", ts=None):
    """把一次检测结果写入共享状态并入队；返回 (is_ng, 缺陷数)。"""
    dets = result.get("detections") or []
    is_ng = bool(dets)
    ts = ts or _iso_now()
    streak_box = {"value": 0}

    def mutate(st):
        streak = int(st.get("ng_streak", 0))
        streak = streak + 1 if is_ng else 0
        streak_box["value"] = streak
        st["ng_streak"] = streak
        st["last_result"] = "NG" if is_ng else "OK"
        st["last_ts"] = ts
    update_state(mutate)

    queue.enqueue(TOPIC, {
        "device_id": DEVICE_ID,
        "site": SITE,
        "ts": ts,
        "source": source,
        "image": image,
        "result": "NG" if is_ng else "OK",
        "count": len(dets),
        "ng_streak": streak_box["value"],
        "detections": dets,
    })
    return is_ng, len(dets)


def handle(det, path):
    """处理一张图, 返回 (是否NG, 缺陷数)"""
    result = det.detect(path)
    base = os.path.splitext(os.path.basename(path))[0]

    out_png = os.path.join(D["output_dir"], base + "_det.png")
    det.draw_file(path, result, out_png)
    with open(os.path.join(D["output_dir"], base + ".json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    is_ng, n_def = publish_result(result, os.path.basename(path), "image")

    # 原图归档到 processed, 保证同一张图不会被反复检测
    shutil.move(path, os.path.join(D["processed_dir"], os.path.basename(path)))
    return is_ng, n_def


def _bool_option(d, key, default=True):
    value = d.get(key, default)
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def _camera_error(message, **extra):
    log.error("相机: %s", message)
    try:
        write_camera_state(state_for_error(message, **extra))
    except CameraError as exc:
        log.error("写相机状态失败: %s", exc)


def camera_loop(det, d, detect_enabled=True):
    """实时相机模式；det=None 表示仅预览、不推理。失败不退出，写状态后重试。"""
    while True:
        try:
            spec = CameraSpec(d.get("camera_device"), d.get("camera_width", 1280),
                              d.get("camera_height", 720), d.get("camera_fps", 8))
            break
        except CameraError as exc:
            _camera_error(str(exc))
            time.sleep(10)

    log.info("相机就绪: %s%s", spec, "" if detect_enabled else " (检测已关闭，仅预览)")
    rotate = normalize_rotate(d.get("camera_rotate", 270))
    color_fix = _bool_option(d, "camera_color_fix", True)
    mirror = _bool_option(d, "camera_mirror", False)
    auto_exposure = _bool_option(d, "camera_auto_exposure", True)
    ae = AutoExposure(enabled=auto_exposure)
    ae.setup()
    if auto_exposure and not ae.available:
        log.warning("自动曝光未启用: %s", ae.error)
    elif ae.available:
        log.info("相机自动曝光就绪: %s", ae.subdev)
    log.info("预览显示: 顺时针旋转 %s°, 色彩修正 %s, 左右镜像 %s",
             rotate, "开" if color_fix else "关", "开" if mirror else "关")
    balance = new_balance_state()
    cam = None
    worker = _InferWorker(det) if det is not None else None
    frame_seq = 0
    try:
        last_preview = 0.0
        last_state = 0.0
        last_sample = 0.0
        last_frame_ts = 0.0
        frame_times = []
        last_error = None
        while True:
            if cam is None:
                try:
                    cam = V4L2Camera(spec)
                    cam.open()
                    balance = new_balance_state()
                except CameraError as exc:
                    _camera_error(str(exc), device=spec.device)
                    time.sleep(5)
                    continue

            try:
                frame = cam.read()
            except CameraError as exc:
                last_error = str(exc)
                _camera_error(last_error, device=spec.device)
                cam.close()
                cam = None
                time.sleep(2)
                continue

            now = time.time()
            last_frame_ts = now
            frame_times.append(now)
            frame_times = [t for t in frame_times if now - t <= 5.0]
            ae_state = ae.update(frame, now)

            # 推理在独立线程里只处理最新帧；主循环继续出预览，不等待推理。
            if worker is not None:
                frame_seq += 1
                worker.submit(frame_seq, frame)
                done_seq, result, infer_ms, result_ts, infer_error = worker.snapshot()
                if infer_error:
                    last_error = infer_error
                elif result is not None and last_error and last_error.startswith("推理失败"):
                    last_error = ""
                stale = (result is None) or (now - result_ts > RESULT_MAX_AGE)
                if stale:
                    result = None
            else:
                result = None
                done_seq = 0
                infer_ms = None
                result_ts = 0.0
                infer_error = None
                stale = True

            dets = (result.get("detections") or []) if isinstance(result, dict) else []

            # 每个采集周期尽量写一帧；编码失败保留上一帧，但页面状态会显示错误。
            if now - last_preview >= PREVIEW_INTERVAL:
                try:
                    jpeg = preview_jpeg(det, frame, result, rotate=rotate,
                                        color_fix=color_fix, balance=balance,
                                        mirror=mirror)
                    write_atomic(camera_frame_path(), jpeg)
                    last_preview = now
                    if last_error and not last_error.startswith("推理失败"):
                        last_error = ""
                except CameraError as exc:
                    last_error = str(exc)
                    log.error("相机预览: %s", exc)

            if now - last_state >= STATE_INTERVAL:
                fps = len([t for t in frame_times if now - t <= 2.0]) / 2.0
                enabled_now = det is not None
                fresh_result = enabled_now and not stale and isinstance(result, dict)
                try:
                    write_camera_state(state_for_ok(
                        spec,
                        last_frame_ts=time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(last_frame_ts)),
                        frame_age=round(now - last_frame_ts, 2),
                        infer_ms=round(infer_ms, 1) if (enabled_now and infer_ms is not None and not stale) else None,
                        detect_ts=(time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(result_ts))
                                   if result_ts else None),
                        detect_age_ms=round((now - result_ts) * 1000.0) if result_ts else None,
                        capture_fps=round(fps, 1),
                        last_result=("NG" if dets else "OK") if fresh_result else None,
                        defects=len(dets) if fresh_result else None,
                        detect_enabled=enabled_now,
                        camera_enabled=True,
                        **ae_state,
                        error=last_error or "",
                    ))
                except CameraError as exc:
                    log.error("写相机状态失败: %s", exc)
                last_state = now

            if (det is not None and not stale and isinstance(result, dict)
                    and sample_due(now, last_sample, d.get("camera_event_interval", 2.0))):
                try:
                    publish_result(result, image=None, source="camera")
                    last_sample = now
                except Exception as exc:  # noqa: BLE001
                    log.error("相机结果入队失败: %s", exc)

            delay = (1.0 / spec.fps) - (time.time() - now)
            if delay > 0:
                time.sleep(delay)
    finally:
        if worker is not None:
            worker.close()
        if cam is not None:
            cam.close()


def image_loop(det, d):
    log.info("detect 就绪, 监视 %s (conf=%.2f nms=%.2f)",
             d["image_dir"], float(d["conf_thres"]), float(d["nms_thres"]))
    while True:
        for path in scan():
            t0 = time.time()
            try:
                is_ng, n_def = handle(det, path)
                log.info("%s -> %s, %d 个缺陷, 耗时 %.0fms",
                         os.path.basename(path), "NG" if is_ng else "OK",
                         n_def, (time.time() - t0) * 1000)
            except Exception as exc:  # noqa: BLE001
                log.error("处理 %s 失败: %s", path, exc)
                try:
                    shutil.move(path, os.path.join(D["processed_dir"], os.path.basename(path)))
                except Exception:  # noqa: BLE001
                    pass
        time.sleep(float(d.get("poll_interval", 1.0)))


def main():
    source = str(D.get("source") or "image").lower()
    enabled = _bool_option(D, "enabled", True)
    camera_enabled = _bool_option(D, "camera_enabled", True)
    if source == "camera" and not camera_enabled:
        log.info("detect.camera_enabled=false, 相机已关闭，服务空转(不加载模型)")
        _camera_error("相机已关闭", camera_enabled=False, detect_enabled=enabled)
        while True:
            time.sleep(60)
    if not enabled:
        if source == "camera":
            log.info("detect.enabled=false, 仅预览(不加载模型)")
            return camera_loop(None, D, detect_enabled=False)
        log.info("detect.enabled=false, 服务空转(不加载模型)")
        while True:
            time.sleep(60)

    from detector import Detector
    log.info("加载模型: %s", D["model"])
    try:
        det = Detector(D["model"], D["weight"], D["conf_thres"], D["nms_thres"])
    except Exception as e:  # noqa: BLE001
        log.error("模型加载失败: %s", e)
        return 1   # 退出码非 0 -> systemd 5 秒后重启(模型补上就自动恢复)

    if source == "camera":
        return camera_loop(det, D, detect_enabled=True)
    image_loop(det, D)


if __name__ == "__main__":
    sys.exit(main() or 0)
