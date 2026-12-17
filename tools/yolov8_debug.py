#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""YOLOv8 输出张量诊断: 看 box/score 通道数值分布, 判断后处理为何检不出目标"""
import sys
import numpy as np
import cv2
from rknn3lite.api import RKNN3Lite

CLASSES = ["missing_hole", "mouse_bite", "open_circuit", "short", "spur", "spurious_copper"]


def letterbox(img_bgr, size=640, pad=(114, 114, 114)):
    h, w = img_bgr.shape[:2]
    r = min(size / w, size / h)
    nw, nh = int(round(w * r)), int(round(h * r))
    resized = cv2.resize(img_bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
    canvas = np.full((size, size, 3), pad, dtype=np.uint8)
    dx, dy = (size - nw) // 2, (size - nh) // 2
    canvas[dy:dy + nh, dx:dx + nw] = resized
    return canvas, r, dx, dy


def main():
    model, weight, imgpath = sys.argv[1], sys.argv[2], sys.argv[3]
    rknn = RKNN3Lite()
    assert rknn.load_rknn(model_path=model, weight_path=weight) == 0
    dev = rknn.get_devices_id()
    assert rknn.init_runtime(target="rk1820", core_mask=0x01, device_id=dev[0]) == 0

    ori = cv2.imread(imgpath)
    h0, w0 = ori.shape[:2]
    print("图片尺寸:", w0, "x", h0)
    canvas, r, dx, dy = letterbox(ori)
    rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
    inp = np.expand_dims(rgb, 0).astype(np.uint8)

    outputs = rknn.inference(inputs=[inp])
    out = np.asarray(outputs[0], dtype=np.float32)
    print("输出 shape:", out.shape, "dtype:", out.dtype)
    out = out.reshape(10, -1)  # [10, 8400]
    box = out[:4, :]
    score = out[4:, :]

    print("\n===== box 通道 (cx,cy,w,h) =====")
    for i, name in enumerate(["cx", "cy", "w", "h"]):
        ch = box[i]
        print("    %s: min=%.2f max=%.2f mean=%.2f" % (name, ch.min(), ch.max(), ch.mean()))

    print("\n===== score 通道 (6类) =====")
    for i, name in enumerate(CLASSES):
        ch = score[i]
        print("    %-16s min=%.4f max=%.4f mean=%.4f" % (name, ch.min(), ch.max(), ch.mean()))
    print("  score 全量: min=%.4f max=%.4f" % (score.min(), score.max()))

    maxscore = score.max(axis=0)
    argcls = score.argmax(axis=0)
    print("\n===== 每 anchor max 类分数分布 =====")
    for th in [0.1, 0.25, 0.5, 0.8]:
        print("  max_score > %.2f 的 anchor 数: %d / %d" % (th, int((maxscore > th).sum()), maxscore.size))

    order = maxscore.argsort()[::-1][:20]
    print("\n===== 前20个最高分 anchor =====")
    print("  idx    score  class             cx      cy       w       h")
    for idx in order:
        cx, cy, w, h = box[0, idx], box[1, idx], box[2, idx], box[3, idx]
        print("  %4d  %.4f  %-16s  %.1f  %.1f  %.1f  %.1f" % (idx, maxscore[idx], CLASSES[argcls[idx]], cx, cy, w, h))

    uniq = np.unique(np.round(maxscore, 3))
    print("\n===== max_score 唯一值个数(量化压扁检测): %d =====" % uniq.size)
    print("  前20个唯一值:", uniq[:20])
    rknn.release()


if __name__ == "__main__":
    main()