#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RK1828 (RKNN3) YOLOv8 板端检测脚本 —— 单张图片验证

用法:
    python3 yolov8_detect.py <model.rknn> <model.weight> <image.jpg> [conf=0.25] [nms=0.45]

依赖:
    rknn3_toolkit_lite (板端 aarch64), numpy, opencv-python(或 apt install python3-opencv)

说明:
    模型输出 [1, 4+nc, 8400] = 前4通道(cx,cy,w,h, 640x640空间) + 后nc通道类分数(已sigmoid).
    本脚本做: 反量化 -> cxcywh转xyxy -> 取max类分数 -> 过滤conf -> NMS -> 反letterbox画框.
"""
import sys
import numpy as np
from rknn3lite.api import RKNN3Lite, dump_tensor_attr

# 与训练时一致的6个类别(顺序必须和 data.yaml 相同)
CLASSES = ["missing_hole", "mouse_bite", "open_circuit", "short", "spur", "spurious_copper"]
INPUT_SIZE = 640


def letterbox(img_bgr, size=INPUT_SIZE, pad=(114, 114, 114)):
    """等比缩放+灰边填充到 size x size, 返回 (画布, 缩放比r, 左/上偏移dx,dy)"""
    import cv2
    h, w = img_bgr.shape[:2]
    r = min(size / w, size / h)
    nw, nh = int(round(w * r)), int(round(h * r))
    resized = cv2.resize(img_bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
    canvas = np.full((size, size, 3), pad, dtype=np.uint8)
    dx = (size - nw) // 2
    dy = (size - nh) // 2
    canvas[dy:dy + nh, dx:dx + nw] = resized
    return canvas, r, dx, dy


def dequantize(out, attr):
    """若输出是int8等整型, 用 scale/zero_point 反量化回float; 否则直接转float"""
    if out.dtype in (np.int8, np.uint8, np.int16, np.int32, np.uint16):
        scale = float(getattr(attr.qnt_info, "scale", 1.0))
        zp = int(getattr(attr.qnt_info, "zero_point", 0))
        return (out.astype(np.float32) - zp) * scale
    return out.astype(np.float32)


def nms_boxes(boxes, scores, nms_thres):
    """按分数从高到低做 IoU-NMS, 返回保留的下标"""
    order = scores.argsort()[::-1]
    keep = []
    while order.size > 0:
        i = order[0]
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(boxes[i, 0], boxes[rest, 0])
        yy1 = np.maximum(boxes[i, 1], boxes[rest, 1])
        xx2 = np.minimum(boxes[i, 2], boxes[rest, 2])
        yy2 = np.minimum(boxes[i, 3], boxes[rest, 3])
        inter = np.clip(xx2 - xx1, 0, None) * np.clip(yy2 - yy1, 0, None)
        area_i = (boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1])
        area_o = (boxes[rest, 2] - boxes[rest, 0]) * (boxes[rest, 3] - boxes[rest, 1])
        iou = inter / (area_i + area_o - inter + 1e-6)
        order = rest[iou < nms_thres]
    return keep


def postprocess(out, conf_thres=0.25, nms_thres=0.45):
    """YOLOv8 单张量输出 [1,10,8400] -> (boxes[N,4]xyxy, conf[N], cls[N])"""
    nc = len(CLASSES)
    flat = out.reshape(nc + 4, -1).transpose(1, 0)  # [8400, 10]
    cx, cy, w, h = flat[:, 0], flat[:, 1], flat[:, 2], flat[:, 3]
    x1 = cx - w / 2.0
    y1 = cy - h / 2.0
    x2 = cx + w / 2.0
    y2 = cy + h / 2.0
    scores = flat[:, 4:]
    conf = scores.max(axis=1)
    cls = scores.argmax(axis=1)
    m = conf > conf_thres
    boxes = np.stack([x1[m], y1[m], x2[m], y2[m]], axis=1)
    conf, cls = conf[m], cls[m]
    keep = nms_boxes(boxes, conf, nms_thres)
    return boxes[keep], conf[keep], cls[keep]


def main():
    import cv2
    if len(sys.argv) < 4:
        print("用法: python3 yolov8_detect.py <model.rknn> <model.weight> <image.jpg> [conf] [nms]")
        sys.exit(1)
    model, weight, imgpath = sys.argv[1], sys.argv[2], sys.argv[3]
    conf_t = float(sys.argv[4]) if len(sys.argv) > 4 else 0.25
    nms_t = float(sys.argv[5]) if len(sys.argv) > 5 else 0.45

    rknn = RKNN3Lite(verbose=True)
    print("[1] 加载模型:", model)
    ret = rknn.load_rknn(model_path=model, weight_path=weight)
    assert ret == 0, "load_rknn 失败, ret=%d" % ret

    devices = rknn.get_devices_id()
    print("[2] 检测到设备 id:", devices)
    assert devices, "未检测到 RK1828 设备, 请先跑 rknn-smi 确认卡在线"
    ret = rknn.init_runtime(target="rk1820", core_mask=0x01, device_id=devices[0])
    assert ret == 0, "init_runtime 失败, ret=%d" % ret

    in_attr = rknn.get_inputs_tensor_attr()
    print("[3] 输入张量:"); [dump_tensor_attr(a) for a in in_attr]
    out_attr = rknn.get_outputs_tensor_attr()
    print("[4] 输出张量:"); [dump_tensor_attr(a) for a in out_attr]

    ori = cv2.imread(imgpath)
    assert ori is not None, "读图失败: %s" % imgpath
    h0, w0 = ori.shape[:2]
    canvas, r, dx, dy = letterbox(ori)
    rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
    inp = np.expand_dims(rgb, 0).astype(np.uint8)  # [1,640,640,3]

    print("[5] 推理中...")
    outputs = rknn.inference(inputs=[inp])
    raw = np.asarray(outputs[0])
    print("[6] 原始输出 dtype=%s shape=%s" % (raw.dtype, raw.shape))
    out = dequantize(raw, out_attr[0])

    boxes, conf, cls = postprocess(out, conf_t, nms_t)
    print("[7] 检测到 %d 个目标:" % len(conf))
    for i in range(len(conf)):
        x1 = int((boxes[i, 0] - dx) / r)
        y1 = int((boxes[i, 1] - dy) / r)
        x2 = int((boxes[i, 2] - dx) / r)
        y2 = int((boxes[i, 3] - dy) / r)
        x1, x2 = max(0, min(w0, x1)), max(0, min(w0, x2))
        y1, y2 = max(0, min(h0, y1)), max(0, min(h0, y2))
        name = CLASSES[int(cls[i])] if int(cls[i]) < len(CLASSES) else str(int(cls[i]))
        print("    %-16s conf=%.3f  box=(%d,%d,%d,%d)" % (name, conf[i], x1, y1, x2, y2))
        cv2.rectangle(ori, (x1, y1), (x2, y2), (0, 255, 0), 2)
        cv2.putText(ori, "%s %.2f" % (name, conf[i]), (x1, max(12, y1 - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
    outpath = imgpath.rsplit(".", 1)[0] + "_det.png"
    cv2.imwrite(outpath, ori)
    print("[8] 结果已保存:", outpath)
    rknn.release()


if __name__ == "__main__":
    main()