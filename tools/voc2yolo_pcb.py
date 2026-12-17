#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# VOC -> YOLO converter for PKU-Market-PCB (augmented) dataset
import os, shutil
from xml.etree import ElementTree as ET

SRC = "H:/BaiduNetdiskDownload/VOC_PCB"
DST = "H:/BaiduNetdiskDownload/PCB_YOLO"
SPLITS = ["train", "val", "test"]

# 6 canonical defect classes (confirmed from dataset)
classes = ["missing_hole", "mouse_bite", "open_circuit", "short", "spur", "spurious_copper"]
cls2id = {c: i for i, c in enumerate(classes)}
print("[classes]", classes, flush=True)

os.makedirs(DST, exist_ok=True)
with open(os.path.join(DST, "classes.txt"), "w", encoding="utf-8") as f:
    f.write("\n".join(classes) + "\n")

names = {}
for sp in SPLITS:
    p = os.path.join(SRC, "ImageSets", "Main", sp + ".txt")
    with open(p, "r", encoding="utf-8") as f:
        names[sp] = [ln.strip() for ln in f if ln.strip()]
    print(f"[split] {sp}: {len(names[sp])}", flush=True)

unknown = set()
stats = {"imgs": 0, "boxes": 0, "missing_img": 0, "missing_xml": 0, "hardlink": 0, "copy": 0, "skip_unknown": 0}
for sp in SPLITS:
    img_dir = os.path.join(DST, "images", sp)
    lbl_dir = os.path.join(DST, "labels", sp)
    os.makedirs(img_dir, exist_ok=True)
    os.makedirs(lbl_dir, exist_ok=True)
    for name in names[sp]:
        xp = os.path.join(SRC, "Annotations", name + ".xml")
        ip = os.path.join(SRC, "JPEGImages", name + ".jpg")
        if not os.path.exists(xp):
            stats["missing_xml"] += 1; continue
        if not os.path.exists(ip):
            stats["missing_img"] += 1; continue
        try:
            root = ET.parse(xp).getroot()
        except Exception:
            continue
        size = root.find("size")
        w = int(size.find("width").text); h = int(size.find("height").text)
        lines = []
        for o in root.findall("object"):
            cn = o.find("name").text.strip()
            if cn not in cls2id:
                unknown.add(cn); stats["skip_unknown"] += 1; continue
            bb = o.find("bndbox")
            xmin = float(bb.find("xmin").text); ymin = float(bb.find("ymin").text)
            xmax = float(bb.find("xmax").text); ymax = float(bb.find("ymax").text)
            if xmax <= xmin or ymax <= ymin or w <= 0 or h <= 0:
                continue
            cx = min(max((xmin + xmax) / 2.0 / w, 0.0), 1.0)
            cy = min(max((ymin + ymax) / 2.0 / h, 0.0), 1.0)
            bw = min(max((xmax - xmin) / w, 0.0), 1.0)
            bh = min(max((ymax - ymin) / h, 0.0), 1.0)
            lines.append(f"{cls2id[cn]} {cx:.6f} {cy:.6f} {bw:.6f} {bh:.6f}")
            stats["boxes"] += 1
        with open(os.path.join(lbl_dir, name + ".txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))
        dst_img = os.path.join(img_dir, name + ".jpg")
        try:
            os.link(ip, dst_img)
            stats["hardlink"] += 1
        except Exception:
            shutil.copy2(ip, dst_img)
            stats["copy"] += 1
        stats["imgs"] += 1
    print(f"[done] {sp}: imgs={stats['imgs']} boxes={stats['boxes']}", flush=True)

print("[unknown classes] (should be empty):", unknown, flush=True)
print("[stats]", stats, flush=True)

yaml = ("# PKU-Market-PCB (augmented) -> YOLO format\n"
        f"path: {DST}\n"
        "train: images/train\n"
        "val: images/val\n"
        "test: images/test\n"
        "\n"
        f"nc: {len(classes)}\n"
        f"names: {classes}\n")
with open(os.path.join(DST, "data.yaml"), "w", encoding="utf-8") as f:
    f.write(yaml)

print("[DONE]", DST, flush=True)
