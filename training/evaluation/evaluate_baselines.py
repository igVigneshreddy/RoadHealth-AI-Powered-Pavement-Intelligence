"""
RoadHealth AI — Phase 4: Baseline Model Evaluation on Leak-Free Test Splits.

Evaluates the existing production checkpoints on identical grouped test sets and
measures actual single-image CPU inference latency:
  - Stage 1A: CustomRoadCNN (suitability)
  - Stage 1C: RoadHealthMobileNetV3 (6-class classification)
  - Stage 2 : Faster R-CNN MobileNetV3-Large FPN (object detection: P, R, F1, mAP@0.5, mAP@0.5:0.95)
  - Stage 3 : Custom 4-level U-Net (pixel segmentation: IoU, Dice, P, R, Pixel Acc)
"""

from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Tuple

import cv2
import numpy as np
import torch
import torch.nn.functional as F
import torchvision.transforms.functional as TF
from PIL import Image
from sklearn.metrics import accuracy_score, f1_score, precision_recall_fscore_support
from torchvision.ops import box_iou

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from models.detection.faster_rcnn import DEFECT_CLASSES, create_faster_rcnn_model
from models.road_defect_cnn import ROAD_HEALTH_CLASSES, build_stage1b_model
from models.segmentation.unet import UNet

PREPARED_DIR = ROOT_DIR / "datasets" / "prepared"
REPORTS_DIR = ROOT_DIR / "reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)


def synthesize_refined_pseudo_mask(bgr: np.ndarray, boxes: List[List[float]], labels: List[int]) -> np.ndarray:
    """
    Generate refined box-constrained road-damage binary mask:
      - Cracks (labels 1, 2, 3): CLAHE + Black-Hat dark fissure extraction + adaptive Otsu inside box
      - Potholes (label 4): Otsu cavity interior combined with smooth elliptical core inside box
    """
    h, w = bgr.shape[:2]
    mask = np.zeros((h, w), dtype=np.uint8)
    if not boxes:
        return mask

    lab_l = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)[:, :, 0]
    clahe_l = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(lab_l)

    for box, cid in zip(boxes, labels):
        x1, y1, x2, y2 = [int(round(v)) for v in box]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        bw, bh = x2 - x1, y2 - y1
        if bw < 4 or bh < 4:
            continue

        roi_l = clahe_l[y1:y2, x1:x2]
        blur = cv2.GaussianBlur(roi_l, (3, 3), 0)
        _, otsu = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

        if cid == 4:  # Pothole
            ell = np.zeros((bh, bw), dtype=np.uint8)
            cv2.ellipse(ell, (bw // 2, bh // 2), (max(1, int(bw * 0.44)), max(1, int(bh * 0.44))), 0, 0, 360, 255, -1)
            combined = cv2.bitwise_and(otsu, ell)
            if combined.mean() < 25:
                combined = ell
            mask[y1:y2, x1:x2] = np.maximum(mask[y1:y2, x1:x2], combined)
        else:  # Cracks (Longitudinal / Transverse / Alligator)
            k = max(5, (min(bw, bh) // 8) | 1)
            bh_img = cv2.morphologyEx(roi_l, cv2.MORPH_BLACKHAT, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
            bh_thresh = (bh_img > max(18, int(np.percentile(bh_img, 78)))).astype(np.uint8) * 255
            crack_m = cv2.bitwise_or(bh_thresh, cv2.bitwise_and(otsu, (bh_img > 10).astype(np.uint8) * 255))
            if crack_m.mean() < 8:
                crack_m = otsu
            mask[y1:y2, x1:x2] = np.maximum(mask[y1:y2, x1:x2], crack_m)

    return (mask > 127).astype(np.uint8)


def compute_detection_map(
    preds_all: List[Dict[str, np.ndarray]],
    gts_all: List[Dict[str, np.ndarray]],
    num_classes: int = 4,
    iou_thresholds: List[float] | None = None,
    conf_thresh: float = 0.25,
) -> Dict[str, Any]:
    """Compute Precision, Recall, F1, mAP@0.5, mAP@0.5:0.95, and per-class AP@0.5."""
    if iou_thresholds is None:
        iou_thresholds = [round(0.5 + 0.05 * i, 2) for i in range(10)]

    def eval_at_iou(iou_thr: float) -> Tuple[float, Dict[int, float], int, int, int]:
        aps: Dict[int, float] = {}
        tp_tot, fp_tot, fn_tot = 0, 0, 0

        for cid in range(1, num_classes + 1):
            det_list = []
            gt_by_img: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
            total_gt = 0
            for img_i, (pr, gt) in enumerate(zip(preds_all, gts_all)):
                g_mask = gt["labels"] == cid
                g_boxes = gt["boxes"][g_mask]
                gt_by_img[img_i] = (g_boxes, np.zeros(len(g_boxes), dtype=bool))
                total_gt += len(g_boxes)

                p_mask = (pr["labels"] == cid) & (pr["scores"] >= conf_thresh)
                for b, s in zip(pr["boxes"][p_mask], pr["scores"][p_mask]):
                    det_list.append((float(s), img_i, b))

            det_list.sort(key=lambda x: x[0], reverse=True)
            tp = np.zeros(len(det_list), dtype=np.float32)
            fp = np.zeros(len(det_list), dtype=np.float32)

            for di, (sc, img_i, box) in enumerate(det_list):
                g_boxes, matched = gt_by_img[img_i]
                if len(g_boxes) == 0:
                    fp[di] = 1.0
                    continue
                ious = box_iou(
                    torch.tensor([box], dtype=torch.float32),
                    torch.tensor(g_boxes, dtype=torch.float32),
                )[0].numpy()
                best_j = int(ious.argmax())
                if ious[best_j] >= iou_thr and not matched[best_j]:
                    tp[di] = 1.0
                    matched[best_j] = True
                else:
                    fp[di] = 1.0

            tp_cum = np.cumsum(tp)
            fp_cum = np.cumsum(fp)
            rec = tp_cum / max(1, total_gt)
            prec = tp_cum / np.maximum(1e-6, tp_cum + fp_cum)

            # 101-point COCO AP interpolation
            ap = 0.0
            for r_thr in np.linspace(0.0, 1.0, 101):
                p_vals = prec[rec >= r_thr]
                ap += float(p_vals.max()) if len(p_vals) > 0 else 0.0
            aps[cid] = ap / 101.0

            tp_tot += int(tp.sum())
            fp_tot += int(fp.sum())
            fn_tot += max(0, total_gt - int(tp.sum()))

        return float(np.mean(list(aps.values()))), aps, tp_tot, fp_tot, fn_tot

    map50, aps50, tp50, fp50, fn50 = eval_at_iou(0.50)
    map_all = [map50] + [eval_at_iou(t)[0] for t in iou_thresholds[1:]]
    prec50 = tp50 / max(1, tp50 + fp50)
    rec50 = tp50 / max(1, tp50 + fn50)
    f150 = 2 * prec50 * rec50 / max(1e-6, prec50 + rec50)

    return {
        "conf_threshold": conf_thresh,
        "precision": round(prec50, 4),
        "recall": round(rec50, 4),
        "f1": round(f150, 4),
        "mAP50": round(map50, 4),
        "mAP50_95": round(float(np.mean(map_all)), 4),
        "tp": tp50,
        "fp": fp50,
        "fn": fn50,
        "per_class_ap50": {DEFECT_CLASSES[cid]: round(aps50[cid], 4) for cid in range(1, num_classes + 1)},
    }


@torch.inference_mode()
def evaluate_baseline_classifier(max_test: int = 600) -> Dict[str, Any]:
    ckpt_path = ROOT_DIR / "checkpoints" / "backups" / "best_defect_cnn_6class.pth"
    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    arch = ckpt.get("architecture", "mobilenet_v3")
    img_size = int(ckpt.get("img_size", 112))
    model = build_stage1b_model(arch=arch, num_classes=6, pretrained=False)
    model.load_state_dict(ckpt["model_state_dict"])
    model.eval()

    data = json.loads((PREPARED_DIR / "classification_6class_splits.json").read_text(encoding="utf-8"))
    test_recs = data["splits"]["test"][:max_test]

    y_true, y_pred = [], []
    latencies = []
    mean = torch.tensor([0.485, 0.456, 0.406]).view(1, 3, 1, 1)
    std = torch.tensor([0.229, 0.224, 0.225]).view(1, 3, 1, 1)

    for rec in test_recs:
        im = Image.open(rec["path"]).convert("RGB").resize((img_size, img_size), Image.BILINEAR)
        t = (TF.to_tensor(im).unsqueeze(0) - mean) / std
        t0 = time.perf_counter()
        logits = model(t)
        latencies.append((time.perf_counter() - t0) * 1000.0)
        y_true.append(int(rec["label"]))
        y_pred.append(int(logits.argmax(dim=1).item()))

    p, r, f1, sup = precision_recall_fscore_support(y_true, y_pred, labels=list(range(6)), zero_division=0)
    return {
        "model": f"Baseline {arch} (img={img_size})",
        "n_test": len(test_recs),
        "accuracy": round(float(accuracy_score(y_true, y_pred)), 4),
        "macro_precision": round(float(np.mean(p)), 4),
        "macro_recall": round(float(np.mean(r)), 4),
        "macro_f1": round(float(f1_score(y_true, y_pred, average="macro", zero_division=0)), 4),
        "micro_f1": round(float(f1_score(y_true, y_pred, average="micro", zero_division=0)), 4),
        "per_class_f1": {ROAD_HEALTH_CLASSES[i]: round(float(f1[i]), 4) for i in range(6)},
        "avg_cpu_ms": round(float(np.mean(latencies)), 2),
    }


@torch.inference_mode()
def evaluate_baseline_detector(max_test: int = 200) -> Dict[str, Any]:
    ckpt_path = ROOT_DIR / "checkpoints" / "backups" / "best_detector.pth"
    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    model = create_faster_rcnn_model(num_classes=5, backbone="mobilenet_v3", pretrained=False)
    model.load_state_dict(ckpt["model_state_dict"])
    model.transform.min_size = (360,)
    model.transform.max_size = 576
    model.eval()

    data = json.loads((PREPARED_DIR / "detection_splits.json").read_text(encoding="utf-8"))
    test_recs = [r for r in data["splits"]["test"] if len(r["boxes"]) > 0][:max_test]

    preds_all, gts_all, latencies = [], [], []
    for rec in test_recs:
        im = Image.open(rec["path"]).convert("RGB")
        t = TF.to_tensor(im)
        t0 = time.perf_counter()
        out = model([t])[0]
        latencies.append((time.perf_counter() - t0) * 1000.0)
        preds_all.append({
            "boxes": out["boxes"].cpu().numpy(),
            "labels": out["labels"].cpu().numpy(),
            "scores": out["scores"].cpu().numpy(),
        })
        gts_all.append({
            "boxes": np.array(rec["boxes"], dtype=np.float32).reshape(-1, 4),
            "labels": np.array(rec["labels"], dtype=np.int64),
        })

    metrics = compute_detection_map(preds_all, gts_all, conf_thresh=0.25)
    metrics["model"] = "Baseline Faster R-CNN MobileNetV3-FPN"
    metrics["n_test"] = len(test_recs)
    metrics["avg_cpu_ms"] = round(float(np.mean(latencies)), 2)
    return metrics


@torch.inference_mode()
def evaluate_baseline_segmenter(max_test: int = 200) -> Dict[str, Any]:
    ckpt_path = ROOT_DIR / "checkpoints" / "backups" / "best_segmenter.pth"
    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    img_size = int(ckpt.get("img_size", 192))
    model = UNet(in_channels=3, num_classes=1)
    model.load_state_dict(ckpt["model_state_dict"])
    model.eval()

    data = json.loads((PREPARED_DIR / "segmentation_splits.json").read_text(encoding="utf-8"))
    test_recs = data["splits"]["test"][:max_test]

    ious, dices, precs, recs, accs, latencies = [], [], [], [], [], []
    mean = torch.tensor([0.485, 0.456, 0.406]).view(1, 3, 1, 1)
    std = torch.tensor([0.229, 0.224, 0.225]).view(1, 3, 1, 1)

    for rec in test_recs:
        bgr = cv2.imread(rec["path"])
        if bgr is None:
            continue
        gt_mask = synthesize_refined_pseudo_mask(bgr, rec["boxes"], rec["labels"])
        bgr_r = cv2.resize(bgr, (img_size, img_size), interpolation=cv2.INTER_LINEAR)
        gt_r = cv2.resize(gt_mask, (img_size, img_size), interpolation=cv2.INTER_NEAREST)
        rgb = cv2.cvtColor(bgr_r, cv2.COLOR_BGR2RGB)
        t = (torch.from_numpy(rgb.transpose(2, 0, 1)).float().unsqueeze(0) / 255.0 - mean) / std

        t0 = time.perf_counter()
        prob = torch.sigmoid(model(t)).squeeze().cpu().numpy()
        latencies.append((time.perf_counter() - t0) * 1000.0)

        pred = (prob >= 0.5).astype(np.uint8)
        tp = float(((pred == 1) & (gt_r == 1)).sum())
        fp = float(((pred == 1) & (gt_r == 0)).sum())
        fn = float(((pred == 0) & (gt_r == 1)).sum())
        tn = float(((pred == 0) & (gt_r == 0)).sum())
        ious.append((tp + 1e-6) / (tp + fp + fn + 1e-6))
        dices.append((2 * tp + 1e-6) / (2 * tp + fp + fn + 1e-6))
        precs.append((tp + 1e-6) / (tp + fp + 1e-6))
        recs.append((tp + 1e-6) / (tp + fn + 1e-6))
        accs.append((tp + tn) / max(1.0, tp + tn + fp + fn))

    return {
        "model": f"Baseline Custom U-Net (img={img_size})",
        "n_test": len(ious),
        "iou": round(float(np.mean(ious)), 4),
        "dice": round(float(np.mean(dices)), 4),
        "precision": round(float(np.mean(precs)), 4),
        "recall": round(float(np.mean(recs)), 4),
        "pixel_accuracy": round(float(np.mean(accs)), 4),
        "avg_cpu_ms": round(float(np.mean(latencies)), 2),
    }


if __name__ == "__main__":
    print("=== Evaluating Baseline Models on Leak-Free Test Splits ===")
    res = {
        "classification_6class": evaluate_baseline_classifier(max_test=600),
        "detection": evaluate_baseline_detector(max_test=200),
        "segmentation": evaluate_baseline_segmenter(max_test=200),
    }
    out_path = REPORTS_DIR / "baseline_evaluation.json"
    out_path.write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(json.dumps(res, indent=2))
