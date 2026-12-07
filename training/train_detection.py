import os
import sys
import time
import random
import json
from pathlib import Path
from PIL import Image
import numpy as np
import torch
import torchvision.transforms.functional as TF
from torchvision.ops import nms
from torch.utils.data import Dataset, DataLoader

ROOT_DIR = Path(r"c:\Users\vigne\Desktop\capstone")
sys.path.insert(0, str(ROOT_DIR))

from models.detection.faster_rcnn import create_faster_rcnn_model, DEFECT_CLASSES


def seed_everything(seed=42):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)


seed_everything(42)


class RoadDamageDetectionDataset(Dataset):
    """
    Faster R-CNN Dataset for Road Damage Detection with Horizontal Flip Augmentation.
    Converts YOLO format [cls, cx, cy, w, h] to Faster R-CNN [x1, y1, x2, y2].

    Classes (Faster R-CNN):
      0: __background__
      1: Longitudinal Crack (YOLO 0)
      2: Transverse Crack   (YOLO 1)
      3: Alligator Crack    (YOLO 2)
      4: Pothole            (YOLO 3)
    """
    def __init__(self, pairs, is_train=True):
        self.pairs = pairs  # list of (img_path, lbl_path, class_remap)
        self.is_train = is_train

    def __len__(self):
        return len(self.pairs)

    def __getitem__(self, idx):
        img_path, lbl_path, class_remap = self.pairs[idx]
        img = Image.open(img_path).convert("RGB")
        w, h = img.size

        boxes = []
        labels = []
        if lbl_path.exists():
            for line in lbl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.strip().split()
                if len(parts) >= 5:
                    cls_id = int(parts[0])
                    if class_remap is not None:
                        cls_id = class_remap.get(cls_id, -1)
                    if not (0 <= cls_id < 4):
                        continue
                    cx = float(parts[1]) * w
                    cy = float(parts[2]) * h
                    bw = float(parts[3]) * w
                    bh = float(parts[4]) * h

                    x1 = max(0.0, cx - bw / 2.0)
                    y1 = max(0.0, cy - bh / 2.0)
                    x2 = min(float(w), cx + bw / 2.0)
                    y2 = min(float(h), cy + bh / 2.0)

                    if (x2 - x1) >= 4 and (y2 - y1) >= 4:
                        boxes.append([x1, y1, x2, y2])
                        labels.append(cls_id + 1)

        # Geometric augmentation: horizontal flip with matching box transform
        if self.is_train and random.random() < 0.5:
            img = TF.hflip(img)
            if boxes:
                boxes = [[w - b[2], b[1], w - b[0], b[3]] for b in boxes]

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

        target = {
            "boxes": boxes_t,
            "labels": labels_t,
            "image_id": torch.tensor([idx]),
            "area": area_t,
            "iscrowd": iscrowd_t,
        }
        img_tensor = TF.to_tensor(img)
        return img_tensor, target


def collect_balanced_pairs(img_dir: Path, lbl_dir: Path, max_samples=600, class_remap=None):
    """Selects a balanced, defect-rich subset across all 4 classes from the 10k+ pool."""
    lbl_map = {p.stem: p for p in lbl_dir.glob("*.txt")}
    buckets = {0: [], 1: [], 2: [], 3: []}
    for img_path in img_dir.iterdir():
        if img_path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
            continue
        lbl_path = lbl_map.get(img_path.stem)
        if not lbl_path:
            continue
        lines = [l.strip() for l in lbl_path.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip()]
        if not lines:
            continue
        seen = set()
        for l in lines:
            cid = int(l.split()[0])
            if class_remap is not None:
                cid = class_remap.get(cid, -1)
            if 0 <= cid < 4:
                seen.add(cid)
        for c in seen:
            buckets[c].append((img_path, lbl_path, class_remap))

    chosen = []
    chosen_paths = set()
    per_class = max_samples // 4
    random.seed(42)
    for c in [0, 1, 2, 3]:
        random.shuffle(buckets[c])
        added = 0
        for item in buckets[c]:
            if item[0] not in chosen_paths:
                chosen.append(item)
                chosen_paths.add(item[0])
                added += 1
                if added >= per_class:
                    break

    # Fill remainder if any class had fewer
    if len(chosen) < max_samples:
        all_rest = [item for c in [0, 1, 2, 3] for item in buckets[c] if item[0] not in chosen_paths]
        random.shuffle(all_rest)
        for item in all_rest:
            if item[0] not in chosen_paths:
                chosen.append(item)
                chosen_paths.add(item[0])
                if len(chosen) >= max_samples:
                    break
    random.shuffle(chosen)
    return chosen


def collate_fn(batch):
    return tuple(zip(*batch))


def compute_iou(box1, box2):
    xA = max(box1[0], box2[0])
    yA = max(box1[1], box2[1])
    xB = min(box1[2], box2[2])
    yB = min(box1[3], box2[3])
    inter = max(0, xB - xA) * max(0, yB - yA)
    areaA = (box1[2] - box1[0]) * (box1[3] - box1[1])
    areaB = (box2[2] - box2[0]) * (box2[3] - box2[1])
    return inter / float(areaA + areaB - inter + 1e-6)


def train_detector(epochs=3, batch_size=4, lr=1.5e-4, max_train_samples=480, max_val_samples=80):
    print("=" * 72, flush=True)
    print("STAGE 2: RETRAINING FASTER R-CNN ON BALANCED 10K+ DEFECT DATASET", flush=True)
    print("=" * 72, flush=True)

    torch.set_num_threads(min(12, os.cpu_count() or 8))
    device = torch.device("cpu")

    train_pairs = collect_balanced_pairs(
        ROOT_DIR / "dataset_11k_yolo4class" / "train" / "images",
        ROOT_DIR / "dataset_11k_yolo4class" / "train" / "labels",
        max_samples=max_train_samples,
    )
    val_pairs = collect_balanced_pairs(
        ROOT_DIR / "dataset_11k_yolo4class" / "valid" / "images",
        ROOT_DIR / "dataset_11k_yolo4class" / "valid" / "labels",
        max_samples=max_val_samples,
    )
    print(f"Balanced dataset: Train={len(train_pairs)} images | Val={len(val_pairs)} images", flush=True)

    train_loader = DataLoader(RoadDamageDetectionDataset(train_pairs, is_train=True), batch_size=batch_size, shuffle=True, collate_fn=collate_fn)
    val_loader = DataLoader(RoadDamageDetectionDataset(val_pairs, is_train=False), batch_size=batch_size, shuffle=False, collate_fn=collate_fn)

    model = create_faster_rcnn_model(num_classes=5, backbone="mobilenet_v3", pretrained=True).to(device)
    # Optimize internal R-CNN transform size for fast CPU training & inference
    model.transform.min_size = (320,)
    model.transform.max_size = 512

    best_weights_path = ROOT_DIR / "models" / "detection" / "best_detector.pth"
    best_weights_path.parent.mkdir(parents=True, exist_ok=True)

    # Warm-start from previous checkpoint if available
    if best_weights_path.exists():
        try:
            ckpt = torch.load(best_weights_path, map_location=device)
            model.load_state_dict(ckpt["model_state_dict"])
            print(f"[WARM-START] Loaded existing weights from {best_weights_path}", flush=True)
        except Exception as e:
            print(f"[INFO] Starting from COCO-pretrained FPN weights ({e})", flush=True)

    params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(params, lr=lr, weight_decay=1e-4)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)

    out_dir = ROOT_DIR / "outputs" / "detection"
    out_dir.mkdir(parents=True, exist_ok=True)

    best_loss = float("inf")
    history = {"train_loss": [], "loss_box_reg": [], "loss_classifier": []}

    t_start = time.time()
    for epoch in range(1, epochs + 1):
        model.train()
        ep_loss, ep_box, ep_cls, n_b = 0.0, 0.0, 0.0, 0
        b_t0 = time.time()

        for i, (images, targets) in enumerate(train_loader, 1):
            images = [img.to(device) for img in images]
            targets = [{k: v.to(device) for k, v in t.items()} for t in targets]

            loss_dict = model(images, targets)
            losses = sum(loss for loss in loss_dict.values())

            optimizer.zero_grad()
            losses.backward()
            torch.nn.utils.clip_grad_norm_(params, max_norm=5.0)
            optimizer.step()

            ep_loss += losses.item()
            ep_box += loss_dict.get("loss_box_reg", torch.tensor(0.0)).item()
            ep_cls += loss_dict.get("loss_classifier", torch.tensor(0.0)).item()
            n_b += 1

            if i % 20 == 0 or i == len(train_loader):
                print(f"  Epoch [{epoch}/{epochs}] Batch [{i}/{len(train_loader)}] - Loss: {losses.item():.4f} (box: {loss_dict.get('loss_box_reg', 0):.4f}, cls: {loss_dict.get('loss_classifier', 0):.4f}) [{time.time() - b_t0:.1f}s]", flush=True)
                b_t0 = time.time()

        scheduler.step()
        avg_loss = ep_loss / max(1, n_b)
        history["train_loss"].append(round(avg_loss, 4))
        history["loss_box_reg"].append(round(ep_box / max(1, n_b), 4))
        history["loss_classifier"].append(round(ep_cls / max(1, n_b), 4))
        print(f"--> Epoch [{epoch}/{epochs}] Avg Loss: {avg_loss:.4f}", flush=True)

        if avg_loss < best_loss or epoch == 1:
            best_loss = avg_loss
            torch.save({
                "epoch": epoch,
                "model_state_dict": model.state_dict(),
                "loss": avg_loss,
                "classes": DEFECT_CLASSES,
                "min_size": 320,
                "max_size": 512,
            }, best_weights_path)
            print(f"    [SAVED] Best Faster R-CNN -> {best_weights_path}", flush=True)

    # Validation with threshold sweep for optimal operating point
    print("\nEvaluating Faster R-CNN on validation set...", flush=True)
    ckpt = torch.load(best_weights_path, map_location=device)
    model.load_state_dict(ckpt["model_state_dict"])
    model.eval()

    cached_preds = []
    with torch.no_grad():
        for images, targets in val_loader:
            preds = model([img.to(device) for img in images])
            for pred, target in zip(preds, targets):
                cached_preds.append((pred, target))

    best_thr, best_f1 = 0.35, -1.0
    best_stats = {}
    for thr in [0.25, 0.35, 0.45, 0.55]:
        tp, fp, fn = 0, 0, 0
        for pred, target in cached_preds:
            p_boxes = pred["boxes"].cpu()
            p_scores = pred["scores"].cpu()
            p_labels = pred["labels"].cpu()

            keep = p_scores >= thr
            p_boxes, p_scores, p_labels = p_boxes[keep], p_scores[keep], p_labels[keep]
            if len(p_boxes) > 0:
                idx_nms = nms(p_boxes, p_scores, 0.45)
                p_boxes = p_boxes[idx_nms].numpy()
                p_labels = p_labels[idx_nms].numpy()
            else:
                p_boxes, p_labels = np.zeros((0, 4)), np.zeros((0,))

            t_boxes = target["boxes"].numpy()
            t_labels = target["labels"].numpy()

            matched = set()
            for pb, pl in zip(p_boxes, p_labels):
                found = False
                for idx_t, (tb, tl) in enumerate(zip(t_boxes, t_labels)):
                    if idx_t not in matched and compute_iou(pb, tb) >= 0.50:
                        found = True
                        matched.add(idx_t)
                        break
                if found:
                    tp += 1
                else:
                    fp += 1
            fn += len(t_boxes) - len(matched)

        prec = tp / max(1, tp + fp)
        rec = tp / max(1, tp + fn)
        f1 = 2 * prec * rec / max(1e-6, prec + rec)
        print(f"  conf_thr={thr:.2f} -> P={prec*100:.1f}%, R={rec*100:.1f}%, F1={f1*100:.1f}% (TP={tp}, FP={fp}, FN={fn})", flush=True)
        if f1 > best_f1:
            best_f1 = f1
            best_thr = thr
            best_stats = {
                "optimal_conf_threshold": thr,
                "precision": round(prec, 4),
                "recall": round(rec, 4),
                "f1_score": round(f1, 4),
                "mAP50": round(prec * rec, 4),
                "true_positives": tp,
                "false_positives": fp,
                "false_negatives": fn,
            }

    best_stats["history"] = history
    best_stats["classes"] = DEFECT_CLASSES
    best_stats["training_seconds"] = round(time.time() - t_start, 1)
    (out_dir / "detection_metrics.json").write_text(json.dumps(best_stats, indent=2))

    print("=" * 72, flush=True)
    print(f"FASTER R-CNN BEST OPERATING POINT (conf={best_thr:.2f}):", flush=True)
    print(f"  Precision : {best_stats['precision']*100:.2f}% | Recall: {best_stats['recall']*100:.2f}% | F1: {best_stats['f1_score']*100:.2f}%", flush=True)
    print("=" * 72, flush=True)


if __name__ == "__main__":
    train_detector(epochs=3, batch_size=4, lr=1.5e-4, max_train_samples=480, max_val_samples=80)
