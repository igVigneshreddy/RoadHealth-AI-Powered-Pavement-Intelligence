"""
RoadHealth AI — Stage 2 Faster R-CNN Fine-Tuning on Fresh Online Multi-Country + Indian Roads (Zero YOLO).

Fine-tunes `models/detection/best_detector.pth` (Faster R-CNN MobileNetV3-Large FPN) on a
balanced 1,600-image subset from the freshly downloaded 12,150 online RDD2022 images
(`data/online_12k_boxes.json`):
  - clean_road (0 boxes — hard-negative suppression of shadow/highway false positives)
  - Longitudinal Crack (D00)
  - Transverse Crack (D10)
  - Alligator Crack (D20)
  - Pothole (D40)

Prioritizes Indian road captures (`India_*.jpg`) alongside Japan/Czech/Norway/USA diversity.
"""

from __future__ import annotations

import json
import os
import random
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Tuple

import torch
import torchvision.transforms.functional as TF
from PIL import Image, ImageEnhance
from torch.utils.data import DataLoader, Dataset
from torchvision.ops import box_iou

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from models.detection.faster_rcnn import DEFECT_CLASSES, create_faster_rcnn_model

torch.set_num_threads(min(12, os.cpu_count() or 8))

NAME_TO_CLASS_ID = {
    "longitudinal_crack": 1,
    "transverse_crack": 2,
    "alligator_crack": 3,
    "pothole": 4,
}


class OnlineRoadDetectionDataset(Dataset):
    """Dataset of freshly downloaded online road images with `[x, y, w, h]` -> `[x1, y1, x2, y2]` boxes."""

    def __init__(self, records: List[Dict[str, Any]], is_train: bool = True) -> None:
        self.records = records
        self.is_train = is_train

    def __len__(self) -> int:
        return len(self.records)

    def __getitem__(self, idx: int) -> Tuple[torch.Tensor, Dict[str, torch.Tensor]]:
        rec = self.records[idx]
        img = Image.open(rec["path"]).convert("RGB")
        w, h = img.size

        boxes: List[List[float]] = []
        labels: List[int] = []
        for cat, bb in zip(rec.get("categories", []), rec.get("bboxes", [])):
            cid = NAME_TO_CLASS_ID.get(str(cat).strip().lower())
            if cid is None or len(bb) != 4:
                continue
            bx, by, bw, bh = [float(v) for v in bb]
            x1 = max(0.0, bx)
            y1 = max(0.0, by)
            x2 = min(float(w), bx + bw)
            y2 = min(float(h), by + bh)
            if (x2 - x1) >= 6.0 and (y2 - y1) >= 6.0:
                boxes.append([x1, y1, x2, y2])
                labels.append(cid)

        if self.is_train:
            if random.random() < 0.5:
                img = TF.hflip(img)
                if boxes:
                    boxes = [[w - b[2], b[1], w - b[0], b[3]] for b in boxes]
            if random.random() < 0.65:
                img = ImageEnhance.Brightness(img).enhance(random.uniform(0.80, 1.22))
                img = ImageEnhance.Contrast(img).enhance(random.uniform(0.85, 1.25))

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

        return TF.to_tensor(img), {
            "boxes": boxes_t,
            "labels": labels_t,
            "image_id": torch.tensor([idx]),
            "area": area_t,
            "iscrowd": iscrowd_t,
        }


def collate_fn(batch: List[Tuple[torch.Tensor, Dict[str, torch.Tensor]]]):
    return tuple(zip(*batch))


def build_balanced_splits(
    boxes_json: Path,
    per_bucket_train: int = 240,
    per_bucket_val: int = 40,
    seed: int = 42,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    rng = random.Random(seed)
    all_recs = json.loads(boxes_json.read_text(encoding="utf-8"))
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for rec in all_recs:
        cats = rec.get("categories", [])
        if not cats:
            buckets["clean_road"].append(rec)
        else:
            top_c = Counter(cats).most_common(1)[0][0]
            if top_c in NAME_TO_CLASS_ID:
                buckets[top_c].append(rec)

    train_list: List[Dict[str, Any]] = []
    val_list: List[Dict[str, Any]] = []
    for key in ("clean_road", "longitudinal_crack", "transverse_crack", "alligator_crack", "pothole"):
        items = buckets.get(key, [])
        # Prioritize India photos + shuffled global roads
        india = [x for x in items if "India_" in Path(x["path"]).name]
        other = [x for x in items if "India_" not in Path(x["path"]).name]
        rng.shuffle(india)
        rng.shuffle(other)
        ordered = india + other
        n_tr = min(per_bucket_train, max(0, len(ordered) - per_bucket_val))
        train_list.extend(ordered[:n_tr])
        val_list.extend(ordered[n_tr : n_tr + per_bucket_val])

    rng.shuffle(train_list)
    rng.shuffle(val_list)
    return train_list, val_list


@torch.inference_mode()
def evaluate_detector(model: torch.nn.Module, val_loader: DataLoader, device: torch.device, conf_thresh: float = 0.35) -> Dict[str, Any]:
    model.eval()
    tp = fp = fn = 0
    per_cls_tp: Counter = Counter()
    per_cls_fp: Counter = Counter()
    per_cls_fn: Counter = Counter()

    for images, targets in val_loader:
        imgs = [im.to(device) for im in images]
        preds = model(imgs)
        for pred, tgt in zip(preds, targets):
            keep = pred["scores"] >= conf_thresh
            p_boxes = pred["boxes"][keep].cpu()
            p_labels = pred["labels"][keep].cpu()
            g_boxes = tgt["boxes"]
            g_labels = tgt["labels"]

            if len(g_boxes) == 0:
                fp += len(p_boxes)
                for lb in p_labels.tolist():
                    per_cls_fp[lb] += 1
                continue
            if len(p_boxes) == 0:
                fn += len(g_boxes)
                for lb in g_labels.tolist():
                    per_cls_fn[lb] += 1
                continue

            ious = box_iou(p_boxes, g_boxes)
            matched_gt = set()
            for pi in range(len(p_boxes)):
                best_iou, best_gi = torch.max(ious[pi], dim=0)
                gi = int(best_gi.item())
                if float(best_iou.item()) >= 0.45 and gi not in matched_gt and int(p_labels[pi]) == int(g_labels[gi]):
                    matched_gt.add(gi)
                    tp += 1
                    per_cls_tp[int(p_labels[pi])] += 1
                else:
                    fp += 1
                    per_cls_fp[int(p_labels[pi])] += 1
            for gi in range(len(g_boxes)):
                if gi not in matched_gt:
                    fn += 1
                    per_cls_fn[int(g_labels[gi])] += 1

    prec = tp / max(1, tp + fp)
    rec = tp / max(1, tp + fn)
    f1 = (2 * prec * rec) / max(1e-6, prec + rec)
    return {
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "f1": round(f1, 4),
        "tp": tp,
        "fp": fp,
        "fn": fn,
    }


def main() -> None:
    boxes_json = ROOT_DIR / "data" / "online_12k_boxes.json"
    det_path = ROOT_DIR / "models" / "detection" / "best_detector.pth"
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    train_recs, val_recs = build_balanced_splits(boxes_json, per_bucket_train=200, per_bucket_val=35)
    print(f"[DetTrain] Online RDD2022 balanced split: Train={len(train_recs)} | Val={len(val_recs)}", flush=True)

    train_ds = OnlineRoadDetectionDataset(train_recs, is_train=True)
    val_ds = OnlineRoadDetectionDataset(val_recs, is_train=False)
    train_loader = DataLoader(train_ds, batch_size=8, shuffle=True, num_workers=0, collate_fn=collate_fn)
    val_loader = DataLoader(val_ds, batch_size=8, shuffle=False, num_workers=0, collate_fn=collate_fn)

    model = create_faster_rcnn_model(num_classes=5, backbone="mobilenet_v3", pretrained=False).to(device)
    if det_path.exists():
        ckpt = torch.load(str(det_path), map_location=device)
        model.load_state_dict(ckpt["model_state_dict"])
        print(f"[DetTrain] Loaded existing detector checkpoint ({det_path.name})", flush=True)
    model.transform.min_size = (320,)
    model.transform.max_size = 512

    baseline_val = evaluate_detector(model, val_loader, device, conf_thresh=0.35)
    print(f"[DetTrain] Baseline Val @0.35: {baseline_val}", flush=True)

    optimizer = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=1.8e-4, weight_decay=1e-4)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=2 * len(train_loader), eta_min=2e-5)

    best_f1 = baseline_val["f1"]
    t0 = time.perf_counter()
    for epoch in range(1, 3):
        model.train()
        ep_loss = 0.0
        for step, (images, targets) in enumerate(train_loader, 1):
            imgs = [im.to(device) for im in images]
            tgts = [{k: v.to(device) for k, v in t.items()} for t in targets]
            loss_dict = model(imgs, tgts)
            loss = sum(loss_dict.values())

            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
            optimizer.step()
            scheduler.step()

            ep_loss += float(loss.item())
            if step % 35 == 0 or step == len(train_loader):
                print(f"  [Ep {epoch}/2] step {step:03d}/{len(train_loader):03d} | loss={ep_loss / step:.4f}", flush=True)

        val_res = evaluate_detector(model, val_loader, device, conf_thresh=0.35)
        print(f"Epoch {epoch}/2 Val @0.35: {val_res}", flush=True)
        if val_res["f1"] >= best_f1:
            best_f1 = val_res["f1"]
            torch.save(
                {
                    "model_state_dict": model.state_dict(),
                    "backbone": "mobilenet_v3",
                    "num_classes": 5,
                    "classes": DEFECT_CLASSES,
                    "val_metrics": val_res,
                },
                str(det_path),
            )
            print(f"  -> Saved improved Faster R-CNN checkpoint (F1={best_f1:.4f})", flush=True)

    print(f"[DetTrain] Done in {time.perf_counter() - t0:.1f}s | Best Val F1={best_f1:.4f}", flush=True)


if __name__ == "__main__":
    main()
