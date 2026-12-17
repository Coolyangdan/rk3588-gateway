#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RKNN3 重转脚本(修复 score 通道被 int8 压扁的问题)
------------------------------------------------
根因: 原脚本 quantized_dtype='w8a8'(激活 int8)。输出张量 [1,10,8400] 里
      box(0~640) 和 score(0~1) 共用一个 per-layer scale=2.65，导致 score
      量化后恒为 0。
修法: 激活改用 fp16(不再 int8)。两种等价写法:
      A) quantized_dtype='w16a16' + build(do_quantization=False)  -> 全 fp16, 最稳, 模型最大
      B) quantized_dtype='w4a16'  + build(do_quantization=True, dataset=...) -> 权重量化+激活fp16, 更小更快

用法: python3 convert_fp16.py [best.onnx] [输出前缀] [w16a16|w4a16]
默认: w16a16(全 fp16, 第一次先跑这个保成功)
"""
import sys
from rknn.api import RKNN

ONNX = sys.argv[1] if len(sys.argv) > 1 else "best.onnx"
PREFIX = sys.argv[2] if len(sys.argv) > 2 else "pcb_finetune_fp16"
DTYPE = sys.argv[3] if len(sys.argv) > 3 else "w16a16"

rknn = RKNN(verbose=True)

# 与原脚本唯一的区别就在这两处:
rknn.config(
    mean_values=[[0, 0, 0]],          # 等价旧写法 mean=[[0,0,0]]
    std_values=[[255, 255, 255]],     # 等价旧写法 std=[[255,255,255]]  (uint8/255 -> [0,1])
    target_platform='rk1820',
    input_attrs={'images': {'dtype': 'uint8', 'layout': 'NHWC'}},
    quantized_dtype=DTYPE,            # w16a16 = 全 fp16(不量化)
)

ret = rknn.load_onnx(model=ONNX)
if ret != 0:
    print("load_onnx 失败:", ret)
    sys.exit(1)

if DTYPE == 'w16a16':
    # 纯 fp16: 不量化, 不需要 dataset.txt
    ret = rknn.build(do_quantization=False)
else:
    # 权重量化 + 激活 fp16: 需要标定集 dataset.txt(沿用原脚本那一个即可)
    ret = rknn.build(do_quantization=True, dataset="dataset.txt")

if ret != 0:
    print("build 失败:", ret)
    sys.exit(1)

# 导出: RKNN3 会同时生成 <PREFIX>.rknn 和 <PREFIX>.weight 两个文件
ret = rknn.export_rknn(PREFIX + ".rknn")
if ret != 0:
    print("export 失败:", ret)
    sys.exit(1)

print("转换完成 ->", PREFIX + ".rknn", " + ", PREFIX + ".weight")
rknn.release()
