#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""camera.py / 相机配置离线自测（不接真实相机）。"""
import json
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "project", "gateway")
sys.path.insert(0, GW)

import camera  # noqa: E402
from webui import config_schema  # noqa: E402


class FakeDetector(object):
    def draw(self, frame, result):
        return frame


class CameraTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gw-camera-")
        self.old = os.environ.get("GATEWAY_RUNTIME_DIR")
        os.environ["GATEWAY_RUNTIME_DIR"] = self.tmp

    def tearDown(self):
        if self.old is None:
            os.environ.pop("GATEWAY_RUNTIME_DIR", None)
        else:
            os.environ["GATEWAY_RUNTIME_DIR"] = self.old
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_spec_frame_bytes(self):
        spec = camera.CameraSpec("/dev/video-camera0", 1280, 720, 8)
        self.assertEqual(spec.frame_bytes, 1280 * 720 * 3 // 2)

    def test_spec_bad_device(self):
        with self.assertRaises(camera.CameraError):
            camera.CameraSpec("video0", 1280, 720, 8)

    def test_spec_bad_size(self):
        with self.assertRaises(camera.CameraError):
            camera.CameraSpec("/dev/video0", 320, 240, 8)

    def test_command_nv12(self):
        spec = camera.CameraSpec("/dev/video-camera0", 1280, 720, 8)
        cmd = spec.command()
        self.assertIn("/dev/video-camera0", cmd)
        self.assertTrue(any("pixelformat=NV12" in x for x in cmd))
        self.assertTrue(any("width=1280" in x for x in cmd))
        self.assertIn("--stream-mmap=2", cmd)

    def test_atomic_write(self):
        path = os.path.join(self.tmp, "x.bin")
        camera.write_atomic(path, b"abc")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"abc")

    def test_camera_state_roundtrip(self):
        state = camera.state_for_ok(
            camera.CameraSpec("/dev/video-camera0", 640, 480, 5),
            last_result="NG", defects=2, infer_ms=12.3)
        camera.write_camera_state(state)
        got = camera.read_camera_state()
        self.assertTrue(got.get("ok"))
        self.assertEqual(got.get("defects"), 2)
        self.assertEqual(got.get("width"), 640)

    def test_frame_fresh(self):
        path = camera.camera_frame_path()
        camera.write_atomic(path, b"jpg")
        self.assertTrue(camera.frame_fresh(path))
        old = time.time() - 30
        os.utime(path, (old, old))
        self.assertFalse(camera.frame_fresh(path))

    def test_sample_due(self):
        self.assertTrue(camera.sample_due(10, 0, 2))
        self.assertFalse(camera.sample_due(10, 9, 2))
        self.assertTrue(camera.sample_due(11.1, 9, 2))

    def test_preview_jpeg(self):
        import numpy as np
        frame = np.zeros((48, 64, 3), dtype=np.uint8)
        data = camera.preview_jpeg(FakeDetector(), frame, {"detections": []})
        self.assertTrue(data.startswith(b"\xff\xd8"))
        self.assertGreater(len(data), 100)

    def test_schema_and_state_fields(self):
        paths = set(f["path"] for p in config_schema.pages()
                    for f in p.get("fields", []))
        for path in ("detect.camera_enabled", "detect.camera_device", "detect.camera_width",
                     "detect.camera_height", "detect.camera_fps",
                     "detect.camera_event_interval", "detect.camera_rotate",
                     "detect.camera_mirror", "detect.camera_color_fix"):
            self.assertIn(path, paths)
        detect_fields = {f["path"]: f for p in config_schema.pages()
                         for f in p.get("fields", []) if p.get("id") == "detect"}
        self.assertFalse(detect_fields["detect.camera_mirror"]["default"])
        self.assertTrue(detect_fields["detect.camera_enabled"]["default"])
        clean, errors = config_schema.validate_values(
            "detect", {"detect.camera_enabled": False,
                       "detect.camera_device": "/dev/video-camera0",
                       "detect.camera_width": 1280, "detect.camera_height": 720,
                       "detect.camera_fps": 8, "detect.camera_event_interval": 2,
                       "detect.camera_rotate": 270, "detect.camera_mirror": True,
                       "detect.camera_color_fix": True})
        self.assertFalse(errors)
        self.assertFalse(clean["detect.camera_enabled"])
        self.assertEqual(clean["detect.camera_width"], 1280)
        self.assertEqual(clean["detect.camera_rotate"], 270)
        self.assertTrue(clean["detect.camera_mirror"])
        self.assertTrue(clean["detect.camera_color_fix"])
        _, bad_rotate = config_schema.validate_values("detect", {"detect.camera_rotate": 45})
        self.assertTrue(bad_rotate)
        _, bad = config_schema.validate_values("detect", {"detect.camera_device": "video0"})
        self.assertTrue(bad)
        # JSON 状态不依赖 /run 固定路径
        raw = json.loads(json.dumps(camera.read_camera_state()))
        self.assertIsInstance(raw, dict)

    def test_rotate_ccw90(self):
        import numpy as np
        frame = np.zeros((2, 3, 3), dtype=np.uint8)
        frame[:, :, 0] = [[1, 2, 3], [4, 5, 6]]
        out = camera.rotate_image(frame, 270)
        self.assertEqual(out.shape, (3, 2, 3))
        self.assertEqual(out[:, :, 0].tolist(), [[3, 6], [2, 5], [1, 4]])
        self.assertEqual(camera.normalize_rotate(45), 270)
        self.assertEqual(camera.normalize_rotate("bad"), 270)
        self.assertEqual(camera.normalize_rotate(0), 0)

    def test_rotate_boxes(self):
        box = [100, 200, 300, 400]
        self.assertEqual(camera.rotate_box(box, 270, 1280, 720), [200, 980, 400, 1180])
        self.assertEqual(camera.rotate_box(box, 90, 1280, 720), [320, 100, 520, 300])
        self.assertEqual(camera.rotate_box(box, 180, 1280, 720), [980, 320, 1180, 520])
        result = {"width": 1280, "height": 720,
                  "detections": [{"cls": "short", "conf": 0.9, "box": box}]}
        shown = camera.rotate_result(result, 270, 1280, 720)
        self.assertEqual((shown["width"], shown["height"]), (720, 1280))
        self.assertEqual(shown["detections"][0]["box"], [200, 980, 400, 1180])
        self.assertEqual(result["detections"][0]["box"], box)

    def test_mirror_image(self):
        import numpy as np
        frame = np.zeros((2, 3, 3), dtype=np.uint8)
        frame[:, :, 0] = [[1, 2, 3], [4, 5, 6]]
        out = camera.mirror_image(frame)
        self.assertEqual(out[:, :, 0].tolist(), [[3, 2, 1], [6, 5, 4]])
        self.assertEqual(frame[:, :, 0].tolist(), [[1, 2, 3], [4, 5, 6]])

    def test_mirror_boxes(self):
        box = [100, 200, 300, 400]
        self.assertEqual(camera.mirror_box(box, 1280, 720), [980, 200, 1180, 400])
        self.assertEqual(camera.mirror_box([-10, 10, 1300, 800], 1280, 720),
                         [0, 10, 1280, 720])
        result = {"width": 1280, "height": 720,
                  "detections": [{"cls": "short", "conf": 0.9, "box": box}]}
        shown = camera.mirror_result(result, 1280, 720)
        self.assertEqual(shown["detections"][0]["box"], [980, 200, 1180, 400])
        self.assertEqual((shown["width"], shown["height"]), (1280, 720))
        self.assertEqual(result["detections"][0]["box"], box)

    def test_preview_mirrored(self):
        import numpy as np
        seen = {}

        class GrabDetector(object):
            def draw(self, frame, result):
                seen["frame"] = frame
                seen["result"] = result
                return frame

        frame = np.zeros((48, 64, 3), dtype=np.uint8)
        frame[:, :8] = (255, 0, 0)
        result = {"width": 64, "height": 48,
                  "detections": [{"cls": "short", "conf": 0.8, "box": [10, 5, 30, 20]}]}
        data = camera.preview_jpeg(GrabDetector(), frame, result,
                                   rotate=0, color_fix=False, mirror=True)
        self.assertTrue(data.startswith(bytes([255, 216])))
        self.assertEqual(seen["result"]["detections"][0]["box"], [34, 5, 54, 20])
        self.assertEqual(int(seen["frame"][0, 60, 0]), 255)
        self.assertEqual(int(seen["frame"][0, 2, 0]), 0)

        camera.preview_jpeg(GrabDetector(), frame, result,
                            rotate=270, color_fix=False, mirror=True)
        self.assertEqual(seen["frame"].shape, (64, 48, 3))
        self.assertEqual(seen["result"]["detections"][0]["box"], [28, 34, 43, 54])

    def test_color_balance(self):
        import numpy as np
        frame = np.zeros((96, 128, 3), dtype=np.uint8)
        frame[:, :, :] = (45, 70, 40)
        frame[28:68, 44:84] = (65, 150, 65)  # 偏绿场景里的白色物体
        out = camera.correct_preview_color(frame)
        self.assertEqual(out.shape, frame.shape)
        self.assertEqual(frame[28, 44].tolist(), [65, 150, 65])
        patch = out[34:62, 50:78].astype(float)
        means = patch.reshape(-1, 3).mean(axis=0)
        self.assertLess(abs(means[2] - means[1]) / means[1], 0.10)
        self.assertLess(abs(means[0] - means[1]) / means[1], 0.10)
        luma = 0.114 * means[0] + 0.587 * means[1] + 0.299 * means[2]
        self.assertGreater(luma, 190)

    def test_color_balance_smoothing(self):
        import numpy as np
        frame = np.zeros((64, 64, 3), dtype=np.uint8)
        frame[:, :, :] = (45, 70, 40)
        frame[20:44, 20:44] = (65, 150, 65)
        state = camera.new_balance_state()
        camera.correct_preview_color(frame, state)
        first = state["r"]
        white = np.full((64, 64, 3), 200, dtype=np.uint8)
        camera.correct_preview_color(white, state)
        self.assertAlmostEqual(state["r"], first * 0.8 + 1.1 * 0.2, places=3)
        black = np.zeros((64, 64, 3), dtype=np.uint8)
        before = dict(state)
        out = camera.correct_preview_color(black, state)
        self.assertEqual(out.tolist(), black.tolist())
        self.assertEqual(state, before)

    def test_preview_rotated_color(self):
        import numpy as np
        seen = {}

        class GrabDetector(object):
            def draw(self, frame, result):
                seen["shape"] = frame.shape
                seen["result"] = result
                return frame

        frame = np.zeros((48, 64, 3), dtype=np.uint8)
        frame[:, :, :] = (45, 70, 40)
        frame[10:30, 20:40] = (65, 150, 65)
        result = {"width": 64, "height": 48,
                  "detections": [{"cls": "short", "conf": 0.8, "box": [10, 5, 30, 20]}]}
        data = camera.preview_jpeg(GrabDetector(), frame, result, rotate=270, color_fix=True)
        self.assertTrue(data.startswith(b"\xff\xd8"))
        self.assertEqual(seen["shape"], (64, 48, 3))
        self.assertEqual((seen["result"]["width"], seen["result"]["height"]), (48, 64))
        self.assertEqual(seen["result"]["detections"][0]["box"], [5, 34, 20, 54])


    def test_preview_without_detector(self):
        import numpy as np
        try:
            import cv2
        except ImportError:
            self.skipTest("cv2 未安装")
        frame = np.zeros((48, 64, 3), dtype=np.uint8)
        frame[:, :, :] = (40, 70, 45)
        frame[:, :8] = (255, 0, 0)
        data = camera.preview_jpeg(None, frame, None, rotate=270,
                                   color_fix=False, mirror=True)
        self.assertTrue(data.startswith(bytes([255, 216])))
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(image.shape, (64, 48, 3))
        blue = (image[:, :, 0] > 200) & (image[:, :, 2] < 80)
        self.assertGreater(int(blue.sum()), 200)

    def test_camera_enabled_schema(self):
        detect_fields = {f["path"]: f for p in config_schema.pages()
                         for f in p.get("fields", []) if p.get("id") == "detect"}
        field = detect_fields.get("detect.camera_enabled")
        self.assertIsNotNone(field)
        self.assertEqual(field.get("label"), "启用相机采集")
        self.assertEqual(field.get("type"), "bool")
        self.assertTrue(field.get("default"))
        self.assertIn("仅相机模式", field.get("help", ""))
        clean, errors = config_schema.validate_values(
            "detect", {"detect.camera_enabled": False})
        self.assertFalse(errors)
        self.assertFalse(clean["detect.camera_enabled"])
        _, bad = config_schema.validate_values(
            "detect", {"detect.camera_enabled": "not-a-bool"})
        self.assertTrue(bad)

    # ---- IMX415 用户态自动曝光/增益 ----

    def _subdev_tree(self, value_exp=2242, value_gain=0):
        import types
        base = tempfile.mkdtemp(prefix="ae-", dir=self.tmp)
        sysroot = os.path.join(base, "sys")
        devroot = os.path.join(base, "dev")
        os.makedirs(os.path.join(sysroot, "v4l-subdev2"))
        os.makedirs(devroot)
        with open(os.path.join(sysroot, "v4l-subdev2", "name"), "w", encoding="utf-8") as f:
            f.write("m03_b_imx415 2-001a\n")
        with open(os.path.join(devroot, "v4l-subdev2"), "wb") as f:
            f.write(b"")
        calls = []
        listing = (
            "exposure 0x00980911 (int) : min=4 max=2242 step=1 default=2242 value=%d\n"
            "analogue_gain 0x00980913 (int) : min=0 max=240 step=1 default=0 value=%d\n"
        ) % (value_exp, value_gain)

        class Runner(object):
            def __init__(self, rc=0):
                self.rc = rc

            def __call__(self, cmd):
                calls.append(list(cmd))
                if "--list-ctrls" in cmd:
                    return types.SimpleNamespace(returncode=0, stdout=listing, stderr="")
                return types.SimpleNamespace(returncode=self.rc, stdout="", stderr="boom" if self.rc else "")

        return sysroot, devroot, Runner(), calls

    def _frame(self, value=0):
        import numpy as np
        return np.full((48, 64, 3), int(value), dtype=np.uint8)

    def test_ae_setup_and_state(self):
        sysroot, devroot, runner, calls = self._subdev_tree()
        ae = camera.AutoExposure(enabled=True, runner=runner,
                                 subdev_root=sysroot, dev_root=devroot)
        self.assertTrue(ae.setup())
        self.assertTrue(ae.available)
        self.assertEqual(ae.exposure, 2242)
        self.assertEqual(ae.gain, 0)
        self.assertIn("v4l-subdev2", ae.subdev)
        self.assertEqual(calls[-1][-1], "--list-ctrls")
        self.assertTrue(ae.snapshot()["ae_enabled"])

    def test_ae_missing_subdev_and_disabled(self):
        sysroot = os.path.join(self.tmp, "empty-sys")
        devroot = os.path.join(self.tmp, "empty-dev")
        os.makedirs(sysroot)
        os.makedirs(devroot)
        ae = camera.AutoExposure(enabled=True, runner=lambda cmd: None,
                                 subdev_root=sysroot, dev_root=devroot)
        self.assertFalse(ae.setup())
        snap = ae.snapshot()
        self.assertFalse(snap["ae_enabled"])
        self.assertIn("未发现", snap["ae_error"])
        called = []
        ae2 = camera.AutoExposure(enabled=False, runner=lambda cmd: called.append(cmd),
                                  subdev_root=sysroot, dev_root=devroot)
        self.assertFalse(ae2.setup())
        ae2.update(self._frame(0), now=1)
        self.assertEqual(called, [])
        self.assertFalse(ae2.snapshot()["ae_enabled"])

    def test_ae_dark_adds_gain_at_max_exposure(self):
        sysroot, devroot, runner, calls = self._subdev_tree(2242, 0)
        ae = camera.AutoExposure(enabled=True, runner=runner,
                                 subdev_root=sysroot, dev_root=devroot, interval=0.5)
        ae.setup()
        ae.update(self._frame(10), now=10.0)
        self.assertGreater(ae.gain, 0)
        self.assertEqual(ae.exposure, 2242)
        self.assertTrue(any("--set-ctrl=exposure=2242,analogue_gain=" in c[-1] for c in calls))

    def test_ae_dark_raises_exposure_first(self):
        sysroot, devroot, runner, calls = self._subdev_tree(4, 0)
        ae = camera.AutoExposure(enabled=True, runner=runner,
                                 subdev_root=sysroot, dev_root=devroot, interval=0)
        ae.setup()
        ae.update(self._frame(10), now=10.0)
        self.assertGreater(ae.exposure, 4)
        self.assertEqual(ae.gain, 0)
        self.assertTrue(any("--set-ctrl=exposure=" in c[-1] and "analogue_gain=0" in c[-1]
                            for c in calls))

    def test_ae_bright_lowers_gain_then_exposure(self):
        sysroot, devroot, runner, calls = self._subdev_tree(2242, 100)
        ae = camera.AutoExposure(enabled=True, runner=runner,
                                 subdev_root=sysroot, dev_root=devroot, interval=0)
        ae.setup()
        ae.update(self._frame(220), now=10.0)
        self.assertLess(ae.gain, 100)
        self.assertEqual(ae.exposure, 2242)
        first_gain = ae.gain
        # 增量为 0 时改为检查降曝光分支：另起一个 gain 已在下限的实例
        sysroot2, devroot2, runner2, calls2 = self._subdev_tree(2242, 0)
        ae2 = camera.AutoExposure(enabled=True, runner=runner2,
                                  subdev_root=sysroot2, dev_root=devroot2, interval=0)
        ae2.setup()
        ae2.update(self._frame(220), now=10.0)
        self.assertLess(ae2.exposure, 2242)
        self.assertEqual(ae2.gain, 0)
        self.assertTrue(any("--set-ctrl=exposure=" in c[-1] for c in calls2))
        self.assertLess(first_gain, 100)

    def test_ae_deadband_and_clamp(self):
        sysroot, devroot, runner, calls = self._subdev_tree(2242, 0)
        ae = camera.AutoExposure(enabled=True, runner=runner,
                                 subdev_root=sysroot, dev_root=devroot, interval=0)
        ae.setup()
        before = list(calls)
        ae.update(self._frame(90), now=10.0)
        self.assertEqual(calls, before)
        # 亮度到极限只发一次钳位后的合法值，不越界
        ae.update(self._frame(0), now=11.0)
        ctrl = [c[-1] for c in calls if "--set-ctrl=" in c[-1]]
        self.assertTrue(ctrl)
        self.assertIn("exposure=2242", ctrl[-1])
        self.assertRegex(ctrl[-1], r"analogue_gain=\d+")
        gain = int(ctrl[-1].split("analogue_gain=")[1].split(",")[0])
        self.assertLessEqual(gain, 240)

    def test_ae_command_failure_disables(self):
        sysroot, devroot, failing, calls = self._subdev_tree(2242, 0)
        failing.rc = 1
        # 重新读取控件正常、设置失败
        ae = camera.AutoExposure(enabled=True, runner=failing,
                                 subdev_root=sysroot, dev_root=devroot, interval=0)
        ae.setup()
        ae.update(self._frame(10), now=10.0)
        snap = ae.snapshot()
        self.assertFalse(snap["ae_enabled"])
        self.assertIn("设置曝光", snap["ae_error"])

    def test_ae_fallback_ranges_and_get_ctrl(self):
        import types
        sysroot, devroot, _, _ = self._subdev_tree()

        class FallbackRunner(object):
            def __init__(self):
                self.calls = []

            def __call__(self, cmd):
                self.calls.append(list(cmd))
                if "--list-ctrls" in cmd:
                    return types.SimpleNamespace(returncode=1, stdout="", stderr="list failed")
                if "--get-ctrl=exposure,analogue_gain" in cmd:
                    return types.SimpleNamespace(returncode=0,
                                                 stdout="exposure: 100\nanalogue_gain: 5\n",
                                                 stderr="")
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        runner = FallbackRunner()
        ae = camera.AutoExposure(enabled=True, runner=runner,
                                 subdev_root=sysroot, dev_root=devroot, interval=0)
        self.assertTrue(ae.setup())
        self.assertTrue(ae.available)
        self.assertEqual(ae.exposure, 100)
        self.assertEqual(ae.gain, 5)
        self.assertEqual(ae.ranges["exposure"], (4, 2242))
        self.assertEqual(ae.ranges["analogue_gain"], (0, 240))
        ae.update(self._frame(10), now=1.0)
        self.assertTrue(ae.available)
        self.assertTrue(any("--set-ctrl=" in c[-1] for c in runner.calls))

    def test_frame_luma(self):
        luma = camera.frame_luma(self._frame(90))
        self.assertAlmostEqual(luma, 90.0, places=1)
        self.assertIsNone(camera.frame_luma(None))

    def test_ae_schema_field(self):
        detect_fields = {f["path"]: f for p in config_schema.pages()
                         for f in p.get("fields", []) if p.get("id") == "detect"}
        field = detect_fields.get("detect.camera_auto_exposure")
        self.assertIsNotNone(field)
        self.assertEqual(field.get("type"), "bool")
        self.assertTrue(field.get("default"))
        clean, errors = config_schema.validate_values(
            "detect", {"detect.camera_auto_exposure": False})
        self.assertFalse(errors)
        self.assertFalse(clean["detect.camera_auto_exposure"])
        _, bad = config_schema.validate_values(
            "detect", {"detect.camera_auto_exposure": "not-a-bool"})
        self.assertTrue(bad)


if __name__ == "__main__":
    unittest.main(verbosity=2)
