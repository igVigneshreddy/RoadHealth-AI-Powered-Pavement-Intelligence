"""
RoadHealth AI — Phase 5B: Stage 2 Faster R-CNN Improvement (Official Torchvision Practices, Zero YOLO).

Adapts training practices from `third_party/torchvision-reference/references/detection`
(linear warmup, CosineAnnealingLR, gradient clipping, multi-class balanced sampling,
higher input resolution min_size=480/max_size=768 to preserve thin cracks, and validation
confidence/NMS threshold sweep) to dramatically improve recall over the 11.79% baseline.

Note: Mask R-CNN is intentionally NOT trained because the workspace contains bounding-box
annotations only (no ground-truth instance segmentation masks).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Tuple

import cv2
import numpy as np
import torch
import torchvision.transforms.functional as TF
from PIL import Image, ImageEnhance
from torch.utils.data import DataLoader, Dataset
from torchvision.ops import nms

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from models.detection.faster_rcnn import DEFECT_CLASSES, create_faster_rcnn_model
from training.evaluation.evaluate_baselines import compute_detection_map

torch.set_num_threads(min(12, os.cpu_count() or 8))

PREPARED_DIR = ROOT_DIR / "datasets" / "prepared"
CKPT_DIR = ROOT_DIR / "checkpoints" / "detection"
REPORTS_DIR = ROOT_DIR / "reports"
VIS_DIR = REPORTS_DIR / "visual_comparisons"
CKPT_DIR.mkdir(parents=True, exist_ok=True)
VIS_DIR.mkdir(parents=True, exist_ok=True)


def seed_everything(seed: int = 42) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)


class RoadDetectionDataset(Dataset):
    def __init__(self, records: List[Dict[str, Any]], is_train: bool = True) -> None:
        self.records = records
        self.is_train = is_train

    def __len__(self) -> int:
        return len(self.records)

    def __getitem__(self, idx: int) -> Tuple[torch.Tensor, Dict[str, torch.Tensor]]:
        rec = self.records[idx]
        im = Image.open(rec["path"]).convert("RGB")
        w, h = im.size
        boxes = [list(b) for b in rec["boxes"]]
        labels = list(rec["labels"])

        if self.is_train:
            if random.random() < 0.5:
                im = TF.hflip(im)
                boxes = [[w - b[2], b[1], w - b[0], b[3]] for b in boxes]
            if random.random() < 0.6:
                im = ImageEnhance.Brightness(im).enhance(random.uniform(0.80, 1.25))
                im = ImageEnhance.Contrast(im).enhance(random.uniform(0.82, 1.25))

        if not boxes:
            boxes_t = torch.zeros((0, 4), dtype=torch.float32)
            labels_t = torch.zeros((0,), dtype=torch.int64)
            area_t = torch.zeros((0,), dtype=torch.float32)
            iscrowd_t = torch.zeros((0,), dtype=torch.int64)
        else:
            boxes_t = torch.tensor(boxes, dtype=torch.float32)
            labels_t = torch.tensor(labels, dtype=torch.int64)
            area_t = (boxes_t[:, 3] - boxes_t[:, 1]) * (boxes_t[:, 2] - boxes_t[:, 0])
            iscrowd_t = torch.zeros((len(boxes),), dtype=torch.int64)

        return TF.to_tensor(im), {
            "boxes": boxes_t,
            "labels": labels_t,
            "image_id": torch.tensor([idx]),
            "area": area_t,
            "iscrowd": iscrowd_t,
        }


def collate_fn(batch):
    return tuple(zip(*batch))


def build_balanced_detection_subset(records: List[Dict[str, Any]], per_class: int, clean_count: int, seed: int = 42) -> List[Dict[str, Any]]:
    rng = random.Random(seed)
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in records:
        buckets[r["primary_class"]].append(r)
    selected = []
    for k in ("longitudinal_crack", "transverse_crack", "alligator_crack", "pothole"):
        items = buckets.get(k, [])
        rng.shuffle(items)
        selected.extend(items[:per_class])
    clean_items = buckets.get("clean_road", [])
    rng.shuffle(clean_items)
    selected.extend(clean_items[:clean_count])
    rng.shuffle(selected)
    return selected


@torch.inference_mode()
def run_detector_eval(model: torch.nn.Module, records: List[Dict[str, Any]], conf_thresh: float = 0.25, nms_iou: float = 0.40) -> Tuple[Dict[str, Any], List[Dict[str, np.ndarray]]]:
    model.eval()
    preds_all, gts_all, latencies = [], [], []
    for rec in records:
        im = Image.open(rec["path"]).convert("RGB")
        t = TF.to_tensor(im)
        t0 = time.perf_counter()
        out = model([t])[0]
        latencies.append((time.perf_counter() - t0) * 1000.0)
        boxes = out["boxes"].cpu()
        scores = out["scores"].cpu()
        labels = out["labels"].cpu()
        if len(boxes) > 0:
            keep = nms(boxes, scores, nms_iou)
            boxes, scores, labels = boxes[keep], scores[keep], labels[keep]
        preds_all.append({"boxes": boxes.numpy(), "labels": labels.numpy(), "scores": scores.numpy()})
        gts_all.append({
            "boxes": np.array(rec["boxes"], dtype=np.float32).reshape(-1, 4),
            "labels": np.array(rec["labels"], dtype=np.int64),
        })
    metrics = compute_detection_map(preds_all, gts_all, conf_thresh=conf_thresh)
    metrics["nms_iou"] = nms_iou
    metrics["avg_cpu_ms"] = round(float(np.mean(latencies)), 2)
    return metrics, preds_all


def save_detection_visuals(
    records: List[Dict[str, Any]],
    base_preds: List[Dict[str, np.ndarray]],
    new_preds: List[Dict[str, np.ndarray]],
    conf_thresh: float,
    max_imgs: int = 4,
) -> None:
    colors = {1: (0, 215, 255), 2: (0, 165, 255), 3: (0, 100, 255), 4: (50, 50, 240)}
    for idx in range(min(max_imgs, len(records))):
        rec = records[idx]
        bgr = cv2.imread(rec["path"])
        if bgr is None:
            continue
        bgr = cv2.resize(bgr, (480, 360))
        sx, sy = 480.0 / rec["width"], 360.0 / rec["height"]

        def draw(img, boxes, labels, scores=None, title=""):
            vis = img.copy()
            for i, (b, l) in enumerate(zip(boxes, labels)):
                if scores is not None and scores[i] < conf_thresh:
                    continue
                x1, y1, x2, y2 = int(b[0] * sx), int(b[1] * sy), int(b[2] * sx), int(b[3] * sy)
                c = colors.get(int(l), (0, 255, 0))
                cv2.rectangle(vis, (x1, y1), (x2, y2), c, 2)
                lbl = DEFECT_CLASSES.get(int(l), str(l))
                txt = f"{lbl[:10]} {scores[i]:.2f}" if scores is not None else lbl[:12]
                cv2.putText(vis, txt, (x1, max(14, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, c, 1, cv2.LINE_AA)
            cv2.putText(vis, title, (8, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2, cv2.LINE_AA)
            return vis

        p_gt = draw(bgr, rec["boxes"], rec["labels"], None, "Ground Truth")
        p_ba = draw(bgr, base_preds[idx]["boxes"], base_preds[idx]["labels"], base_preds[idx]["scores"], "Baseline Faster R-CNN")
        p_nw = draw(bgr, new_preds[idx]["boxes"], new_preds[idx]["labels"], new_preds[idx]["scores"], "Improved Faster R-CNN")
        strip = np.hstack([p_gt, p_ba, p_nw])
        cv2.imwrite(str(VIS_DIR / f"det_comparison_{idx + 1}.png"), strip)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--train-per-class", type=int, default=90)
    parser.add_argument("--clean-train", type=int, default=40)
    parser.add_argument("--val-max", type=int, default=80)
    parser.add_argument("--test-max", type=int, default=200)
    parser.add_argument("--epochs", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=4)
    args = parser.parse_args()

    seed_everything(42)
    t_start = time.time()
    data = json.loads((PREPARED_DIR / "detection_splits.json").read_text(encoding="utf-8"))
    train_recs = build_balanced_detection_subset(data["splits"]["train"], args.train_per_class, args.clean_train, seed=42)
    val_recs = [r for r in data["splits"]["val"] if len(r["boxes"]) > 0][:args.val_max]
    test_recs = [r for r in data["splits"]["test"] if len(r["boxes"]) > 0][:args.test_max]

    print(f"=== Training Improved Faster R-CNN MobileNetV3-FPN (train={len(train_recs)}, val={len(val_recs)}, test={len(test_recs)}, epochs={args.epochs}) ===")
    model = create_faster_rcnn_model(num_classes=5, backbone="mobilenet_v3", pretrained=True)

    # Warm-start from backed-up detector if compatible
    backup_ckpt = ROOT_DIR / "checkpoints" / "backups" / "best_detector.pth"
    if backup_ckpt.exists():
        ck = torch.load(backup_ckpt, map_location="cpu", weights_only=False)
        model.load_state_dict(ck["model_state_dict"], strict=True)
        print("  Loaded warm-start weights from checkpoints/backups/best_detector.pth")

    # Preserve thin cracks with higher working resolution + improved RPN/RoI recall settings
    model.transform.min_size = (480,)
    model.transform.max_size = 768
    model.roi_heads.score_thresh = 0.05
    model.roi_heads.nms_thresh = 0.40
    model.roi_heads.detections_per_img = 60

    train_loader = DataLoader(RoadDetectionDataset(train_recs, is_train=True), batch_size=args.batch_size, shuffle=True, collate_fn=collate_fn, num_workers=0)

    # Freeze early backbone body layers for CPU efficiency; train FPN + RPN + RoI heads
    for p in model.backbone.body.parameters():
        p.requires_grad = False
    trainable_params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(trainable_params, lr=6e-4, weight_decay=1e-4)
    total_steps = args.epochs * max(1, len(train_loader))
    warmup_steps = max(1, int(0.15 * total_steps))

    def lr_lambda(step: int) -> float:
        if step < warmup_steps:
            return float(step + 1) / float(warmup_steps)
        prog = (step - warmup_steps) / max(1, total_steps - warmup_steps)
        return 0.05 + 0.95 * 0.5 * (1.0 + np.cos(np.pi * prog))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lr_lambda)

    best_f1 = -1.0
    best_path = CKPT_DIR / "faster_rcnn_improved.pth"
    history = []

    for ep in range(1, args.epochs + 1):
        model.train()
        loss_sum, nb = 0.0, 0
        for imgs, targets in train_loader:
            optimizer.zero_grad()
            loss_dict = model(list(imgs), list(targets))
            loss = sum(loss_dict.values())
            if torch.isfinite(loss):
                loss.backward()
                torch.nn.utils.clip_grad_norm_(trainable_params, 5.0)
                optimizer.step()
                scheduler.step()
                loss_sum += float(loss.item())
                nb += 1

        val_m, _ = run_detector_eval(model, val_recs, conf_thresh=0.25, nms_iou=0.40)
        avg_loss = round(loss_sum / max(1, nb), 4)
        history.append({"epoch": ep, "train_loss": avg_loss, "val_precision": val_m["precision"], "val_recall": val_m["recall"], "val_f1": val_m["f1"], "val_mAP50": val_m["mAP50"]})
        print(f"  [FasterRCNN] Ep {ep}/{args.epochs} | loss={avg_loss:.4f} | val_P={val_m['precision']:.4f} | val_R={val_m['recall']:.4f} | val_F1={val_m['f1']:.4f} | mAP50={val_m['mAP50']:.4f}")

        if val_m["f1"] > best_f1:
            best_f1 = val_m["f1"]
            torch.save(
                {
                    "backbone": "mobilenet_v3",
                    "num_classes": 5,
                    "classes": DEFECT_CLASSES,
                    "min_size": 480,
                    "max_size": 768,
                    "epoch": ep,
                    "val_metrics": val_m,
                    "history": history,
                    "config": {"epochs": args.epochs, "batch_size": args.batch_size, "lr": 6e-4, "warmup_steps": warmup_steps, "seed": 42},
                    "model_state_dict": model.state_dict(),
                },
                best_path,
            )

    # Reload best & tune confidence threshold on validation set
    best_ck = torch.load(best_path, map_location="cpu", weights_only=False)
    model.load_state_dict(best_ck["model_state_dict"])
    best_thr, best_val_f1 = 0.25, -1.0
    for thr in (0.15, 0.20, 0.25, 0.30, 0.35, 0.40):
        vm, _ = run_detector_eval(model, val_recs, conf_thresh=thr, nms_iou=0.40)
        if vm["f1"] > best_val_f1:
            best_val_f1 = vm["f1"]
            best_thr = thr
    print(f"  [FasterRCNN] Optimal val conf_threshold={best_thr} (val_F1={best_val_f1:.4f})")

    test_m, new_preds = run_detector_eval(model, test_recs, conf_thresh=best_thr, nms_iou=0.40)

    # Also get baseline predictions on first 4 test images for side-by-side visual comparison
    base_model = create_faster_rcnn_model(num_classes=5, backbone="mobilenet_v3", pretrained=False)
    base_model.load_state_dict(torch.load(backup_ckpt, map_location="cpu", weights_only=False)["model_state_dict"])
    base_model.transform.min_size = (360,)
    base_model.transform.max_size = 576
    _, base_preds = run_detector_eval(base_model, test_recs[:4], conf_thresh=0.25, nms_iou=0.35)
    save_detection_visuals(test_recs[:4], base_preds, new_preds[:4], conf_thresh=best_thr, max_imgs=4)

    best_ck["optimal_conf_threshold"] = best_thr
    best_ck["test_metrics"] = test_m
    best_ck["training_seconds"] = round(time.time() - t_start, 2)
    torch.save(best_ck, best_path)

    report = {"checkpoint": str(best_path), "optimal_conf_threshold": best_thr, "training_seconds": best_ck["training_seconds"], "history": history, "test_metrics": test_m}
    (REPORTS_DIR / "detection_experiments.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(test_m, indent=2))


if __name__ == "__main__":
    main()
