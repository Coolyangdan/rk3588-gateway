#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RK1828 (RKNN3) YOLOv8 检测器封装

从已验证的 tools/yolov8_detect.py 抽取成类, 供 detect_service(以及将来的相机模式)复用。

重要: 模型必须用 fp16 转换 (quantized_dtype='w16a16', do_quantization=False)。
      w8a8 会让 box(范围~640) 和 score(范围 0~1) 共用一个 scale,
      score 被量化压扁成全 0, 表现就是"永远 0 检出"。
"""
import numpy as np

# 顺序必须与训练 data.yaml 一致
CLASSES = ["missing_hole", "mouse_bite", "open_circuit", "short", "spur", "spurious_copper"]
INPUT_SIZE = 640


def letterbox(img_bgr, size=INPUT_SIZE, pad=(114, 114, 114)):
    """等比缩放 + 灰边填充到 size x size。返回 (画布, 缩放比r, 左偏移dx, 上偏移dy)"""
    import cv2
    h, w = img_bgr.shape[:2]
    r = min(size / float(w), size / float(h))
    nw, nh = int(round(w * r)), int(round(h * r))
    resized = cv2.resize(img_bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
    canvas = np.full((size, size, 3), pad, dtype=np.uint8)
    dx = (size - nw) // 2
    dy = (size - nh) // 2
    canvas[dy:dy + nh, dx:dx + nw] = resized
    return canvas, r, dx, dy


def dequantize(out, attr):
    """输出是整型时按 scale/zero_point 反量化; fp16/float 直接转 float32"""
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
    """[1, 4+nc, 8400] -> (boxes[N,4] xyxy, conf[N], cls[N]), 坐标仍在 640 空间"""
    nc = len(CLASSES)
    flat = out.reshape(nc + 4, -1).transpose(1, 0)   # [8400, 10]
    cx, cy, w, h = flat[:, 0], flat[:, 1], flat[:, 2], flat[:, 3]
    x1, y1 = cx - w / 2.0, cy - h / 2.0
    x2, y2 = cx + w / 2.0, cy + h / 2.0
    scores = flat[:, 4:]
    conf = scores.max(axis=1)
    cls = scores.argmax(axis=1)
    m = conf > conf_thres
    boxes = np.stack([x1[m], y1[m], x2[m], y2[m]], axis=1)
    conf, cls = conf[m], cls[m]
    keep = nms_boxes(boxes, conf, nms_thres)
    return boxes[keep], conf[keep], cls[keep]


class Detector(object):
    """一次性加载模型, 反复推理(服务常驻场景)。"""

    def __init__(self, model, weight, conf_thres=0.5, nms_thres=0.45, verbose=False):
        from rknn3lite.api import RKNN3Lite
        self.conf_thres = float(conf_thres)
        self.nms_thres = float(nms_thres)
        self.rknn = RKNN3Lite(verbose=verbose)
        ret = self.rknn.load_rknn(model_path=model, weight_path=weight)
        if ret != 0:
            raise RuntimeError("load_rknn 失败 ret=%d (%s)" % (ret, model))
        devices = self.rknn.get_devices_id()
        if not devices:
            raise RuntimeError("未检测到 RK1828, 先跑 rknn-smi 确认算力卡在线")
        ret = self.rknn.init_runtime(target="rk1820", core_mask=0x01, device_id=devices[0])
        if ret != 0:
            raise RuntimeError("init_runtime 失败 ret=%d" % ret)
        self.out_attr = self.rknn.get_outputs_tensor_attr()

    def detect_array(self, img_bgr):
        """输入 BGR ndarray, 返回 {width, height, detections:[{cls,cls_id,conf,box}]}"""
        import cv2
        h0, w0 = img_bgr.shape[:2]
        canvas, r, dx, dy = letterbox(img_bgr)
        rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
        inp = np.expand_dims(rgb, 0).astype(np.uint8)
        outputs = self.rknn.inference(inputs=[inp])
        out = dequantize(np.asarray(outputs[0]), self.out_attr[0])
        boxes, conf, cls = postprocess(out, self.conf_thres, self.nms_thres)

        dets = []
        for i in range(len(conf)):
            # 反 letterbox: 从 640 空间映射回原图
            x1 = int(round((boxes[i, 0] - dx) / r))
            y1 = int(round((boxes[i, 1] - dy) / r))
            x2 = int(round((boxes[i, 2] - dx) / r))
            y2 = int(round((boxes[i, 3] - dy) / r))
            x1, x2 = max(0, min(w0, x1)), max(0, min(w0, x2))
            y1, y2 = max(0, min(h0, y1)), max(0, min(h0, y2))
            cid = int(cls[i])
            dets.append({
                "cls": CLASSES[cid] if cid < len(CLASSES) else str(cid),
                "cls_id": cid,
                "conf": round(float(conf[i]), 4),
                "box": [x1, y1, x2, y2],
            })
        dets.sort(key=lambda d: -d["conf"])
        return {"width": w0, "height": h0, "detections": dets}

    def detect(self, image_path):
        import cv2
        img = cv2.imread(image_path)
        if img is None:
            raise IOError("读图失败: %s" % image_path)
        res = self.detect_array(img)
        res["image"] = image_path
        return res

    def draw(self, img_bgr, result):
        import cv2
        for d in result["detections"]:
            x1, y1, x2, y2 = d["box"]
            cv2.rectangle(img_bgr, (x1, y1), (x2, y2), (0, 255, 0), 2)
            cv2.putText(img_bgr, "%s %.2f" % (d["cls"], d["conf"]),
                        (x1, max(14, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                        (0, 0, 255), 2)
        return img_bgr

    def draw_file(self, image_path, result, out_path):
        import cv2
        img = cv2.imread(image_path)
        if img is None:
            return None
        cv2.imwrite(out_path, self.draw(img, result))
        return out_path

    def release(self):
        try:
            self.rknn.release()
        except Exception:
            pass
