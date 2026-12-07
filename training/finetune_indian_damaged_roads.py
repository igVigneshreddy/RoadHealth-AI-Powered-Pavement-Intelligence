import os
import sys
import time
import random
import json
from pathlib import Path
from PIL import Image, ImageEnhance
import numpy as np
import torch
import torchvision.transforms.functional as TF
from torchvision.ops import nms
from torch.utils.data import Dataset, DataLoader

ROOT_DIR = Path(r"c:\Users\vigne\Desktop\capstone")
sys.path.insert(0, str(ROOT_DIR))

from models.detection.faster_rcnn import create_faster_rcnn_model, DEFECT_CLASSES

torch.set_num_threads(min(12, os.cpu_count() or 8))


def seed_everything(seed=108):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)


seed_everything(108)


class IndianDamagedRoadDataset(Dataset):
    """
    Focused dataset emphasizing heavily damaged roads, multi-defect scenes,
    and Indian-style road conditions (harsh sun, dust, muddy/shadowed asphalt).
    """
    def __init__(self, pairs, is_train=True):
        self.pairs = pairs
        self.is_train = is_train

    def __len__(self):
        return len(self.pairs)

    def __getitem__(self, idx):
        img_path, lbl_path, class_remap = self.pairs[idx]
        img = Image.open(img_path).convert("RGB")
        w, h = img.size

        boxes, labels = [], []
        if lbl_path.exists():
            for line in lbl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.strip().split()
                if len(parts) >= 5:
                    cid = int(parts[0])
                    if class_remap is not None:
                        cid = class_remap.get(cid, -1)
                    if not (0 <= cid < 4):
                        continue
                    cx, cy, bw, bh = float(parts[1]) * w, float(parts[2]) * h, float(parts[3]) * w, float(parts[4]) * h
                    x1, y1 = max(0.0, cx - bw / 2.0), max(0.0, cy - bh / 2.0)
                    x2, y2 = min(float(w), cx + bw / 2.0), min(float(h), cy + bh / 2.0)
                    if (x2 - x1) >= 4 and (y2 - y1) >= 4:
                        boxes.append([x1, y1, x2, y2])
                        labels.append(cid + 1)

        if self.is_train:
            # Horizontal flip with matching box coordinates
            if random.random() < 0.5:
                img = TF.hflip(img)
                if boxes:
                    boxes = [[w - b[2], b[1], w - b[0], b[3]] for b in boxes]
            # Indian daylight / dust / harsh shadow photometric jitter
            if random.random() < 0.7:
                img = ImageEnhance.Brightness(img).enhance(random.uniform(0.75, 1.28))
                img = ImageEnhance.Contrast(img).enhance(random.uniform(0.80, 1.30))
                img = ImageEnhance.Color(img).enhance(random.uniform(0.80, 1.25))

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


from concurrent.futures import ThreadPoolExecutor

def _count_boxes(args):
    ip, lp, rm = args
    try:
        with open(lp, "r", encoding="utf-8", errors="ignore") as f:
            n = sum(1 for l in f if l.strip())
        return (n, Path(ip), Path(lp), rm)
    except Exception:
        return (0, Path(ip), Path(lp), rm)


def collect_damaged_pairs(img_dir: Path, lbl_dir: Path, max_n=100, min_boxes=1, class_remap=None):
    if not img_dir.exists() or not lbl_dir.exists():
        return []
    lbl_map = {os.path.splitext(e.name)[0]: e.path for e in os.scandir(lbl_dir) if e.name.endswith(".txt")}
    tasks = []
    for e in os.scandir(img_dir):
        if e.name.lower().endswith((".jpg", ".jpeg", ".png")):
            lp = lbl_map.get(os.path.splitext(e.name)[0])
            if lp:
                tasks.append((e.path, lp, class_remap))
    random.shuffle(tasks)
    # Sample at most 1,200 files for instant sub-second indexing
    tasks = tasks[:1200]
    with ThreadPoolExecutor(max_workers=8) as ex:
        candidates = [r for r in ex.map(_count_boxes, tasks) if r[0] >= min_boxes]
    candidates.sort(key=lambda x: x[0], reverse=True)
    top_pool = candidates[:max_n * 3]
    random.shuffle(top_pool)
    return [(p, lp, rm) for _, p, lp, rm in top_pool[:max_n]]


def collate_fn(batch):
    return tuple(zip(*batch))


def compute_iou(a, b):
    xA, yA = max(a[0], b[0]), max(a[1], b[1])
    xB, yB = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, xB - xA) * max(0, yB - yA)
    areaA = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    areaB = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / float(areaA + areaB - inter + 1e-6)


def finetune_indian_damaged_roads():
    t0 = time.time()
    print("=" * 72, flush=True)
    print("INDIAN DAMAGED-ROAD FOCUSED FASTER R-CNN FINE-TUNING (TIME-BOXED)", flush=True)
    print("=" * 72, flush=True)

    device = torch.device("cpu")

    # Assemble hard damaged-road training set from ALL 3 sources:
    # 1. Real pothole road dataset (training_data, class 0 -> 3 Pothole)
    p_pot = collect_damaged_pairs(
        ROOT_DIR / "training_data" / "images" / "train",
        ROOT_DIR / "training_data" / "labels" / "train",
        max_n=80, min_boxes=1, class_remap={0: 3},
    )
    # 2. RDD2022 multi-defect roads (rdd_yolo_dataset, includes India roads!)
    p_rdd = collect_damaged_pairs(
        ROOT_DIR / "rdd_yolo_dataset" / "images" / "train",
        ROOT_DIR / "rdd_yolo_dataset" / "labels" / "train",
        max_n=80, min_boxes=2, class_remap=None,
    )
    # 3. Hardest multi-defect roads (>=3 defects per image) from 11k dataset
    p_11k = collect_damaged_pairs(
        ROOT_DIR / "dataset_11k_yolo4class" / "train" / "images",
        ROOT_DIR / "dataset_11k_yolo4class" / "train" / "labels",
        max_n=80, min_boxes=3, class_remap=None,
    )

    train_pairs = p_pot + p_rdd + p_11k
    random.shuffle(train_pairs)

    val_pairs = (
        collect_damaged_pairs(ROOT_DIR / "dataset_11k_yolo4class" / "valid" / "images", ROOT_DIR / "dataset_11k_yolo4class" / "valid" / "labels", max_n=40, min_boxes=2)
        + collect_damaged_pairs(ROOT_DIR / "training_data" / "images" / "val", ROOT_DIR / "training_data" / "labels" / "val", max_n=20, min_boxes=1, class_remap={0: 3})
    )
    print(f"Damaged-road training pool: {len(train_pairs)} images (Pothole={len(p_pot)}, RDD={len(p_rdd)}, 11k-Hard={len(p_11k)}) | Val={len(val_pairs)}", flush=True)

    train_loader = DataLoader(IndianDamagedRoadDataset(train_pairs, is_train=True), batch_size=4, shuffle=True, collate_fn=collate_fn)
    val_loader = DataLoader(IndianDamagedRoadDataset(val_pairs, is_train=False), batch_size=4, shuffle=False, collate_fn=collate_fn)

    model = create_faster_rcnn_model(num_classes=5, backbone="mobilenet_v3", pretrained=False).to(device)
    model.transform.min_size = (320,)
    model.transform.max_size = 512

    best_path = ROOT_DIR / "models" / "detection" / "best_detector.pth"
    if best_path.exists():
        ckpt = torch.load(best_path, map_location=device)
        model.load_state_dict(ckpt["model_state_dict"])
        print(f"[WARM-START] Loaded {best_path}", flush=True)

    params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(params, lr=8e-5, weight_decay=1e-4)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=len(train_loader))

    model.train()
    tot_loss, n_b = 0.0, 0
    bt0 = time.time()
    for i, (images, targets) in enumerate(train_loader, 1):
        # Hard time-guard at 155 seconds so total workflow stays strictly under 5 minutes
        if (time.time() - t0) > 155.0:
            print(f"  [TIME-GUARD] Stopping training loop cleanly at batch {i}/{len(train_loader)} ({time.time()-t0:.1f}s)", flush=True)
            break
        images = [img.to(device) for img in images]
        targets = [{k: v.to(device) for k, v in t.items()} for t in targets]

        loss_dict = model(images, targets)
        loss = sum(l for l in loss_dict.values())

        optimizer.zero_grad()
        loss.backward()
        torch.nn.utils.clip_grad_norm_(params, max_norm=5.0)
        optimizer.step()
        scheduler.step()

        tot_loss += loss.item()
        n_b += 1
        if i % 15 == 0 or i == len(train_loader):
            print(f"  Batch [{i}/{len(train_loader)}] - Loss: {loss.item():.4f} (box: {loss_dict.get('loss_box_reg', 0):.4f}, cls: {loss_dict.get('loss_classifier', 0):.4f}) [{time.time() - bt0:.1f}s]", flush=True)
            bt0 = time.time()

    avg_loss = tot_loss / max(1, n_b)
    torch.save({
        "epoch": "indian_damaged_ft",
        "model_state_dict": model.state_dict(),
        "loss": avg_loss,
        "classes": DEFECT_CLASSES,
        "min_size": 320,
        "max_size": 512,
    }, best_path)
    print(f"[SAVED] Indian damaged-road fine-tuned Faster R-CNN -> {best_path} (Avg Loss: {avg_loss:.4f}, {time.time()-t0:.1f}s)", flush=True)

    # Evaluate on damaged-road validation set
    model.eval()
    tp, fp, fn = 0, 0, 0
    with torch.no_grad():
        for images, targets in val_loader:
            preds = model([img.to(device) for img in images])
            for pred, target in zip(preds, targets):
                pb, ps = pred["boxes"].cpu(), pred["scores"].cpu()
                keep = ps >= 0.30
                pb, ps = pb[keep], ps[keep]
                if len(pb) > 0:
                    idx_n = nms(pb, ps, 0.45)
                    pb = pb[idx_n].numpy()
                else:
                    pb = np.zeros((0, 4))
                tb = target["boxes"].numpy()
                matched = set()
                for b in pb:
                    ok = False
                    for j, t_box in enumerate(tb):
                        if j not in matched and compute_iou(b, t_box) >= 0.45:
                            ok = True
                            matched.add(j)
                            break
                    if ok:
                        tp += 1
                    else:
                        fp += 1
                fn += len(tb) - len(matched)

    prec = tp / max(1, tp + fp)
    rec = tp / max(1, tp + fn)
    f1 = 2 * prec * rec / max(1e-6, prec + rec)
    print(f"DAMAGED-ROAD VAL METRICS (IoU>=0.45, conf>=0.30): Precision={prec*100:.1f}% | Recall={rec*100:.1f}% | F1={f1*100:.1f}% (TP={tp}, FP={fp}, FN={fn})", flush=True)

    out_dir = ROOT_DIR / "outputs" / "detection"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "indian_damaged_ft_metrics.json").write_text(json.dumps({
        "avg_train_loss": round(avg_loss, 4),
        "val_precision": round(prec, 4),
        "val_recall": round(rec, 4),
        "val_f1": round(f1, 4),
        "tp": tp, "fp": fp, "fn": fn,
        "elapsed_seconds": round(time.time() - t0, 1),
    }, indent=2))
    print(f"Total fine-tuning + eval time: {time.time() - t0:.1f}s", flush=True)


if __name__ == "__main__":
    finetune_indian_damaged_roads()
