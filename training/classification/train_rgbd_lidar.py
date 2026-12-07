"""
RoadHealth AI — RGB-D (RGB + RANSAC Plane Residual) Caching & 6-Class Classifier Trainer (Zero YOLO).

Supports the 6 surface-geometry classes:
  0: clean_road
  1: fresh_road
  2: plain_road
  3: cracked
  4: semi_broken
  5: fully_broken

Precomputes & caches normalized `plane_residual` maps (`[-1, 1]` float16 `.npy`) per image
into `datasets/prepared/lidar_residuals/` and trains 4-channel RGB-D `CustomRoadDefectCNN`
(warm-starting channels 0..2 from existing 3-channel weights when available).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import cv2
import numpy as np
import torch
import torch.nn as nn
from PIL import Image
from torch.utils.data import DataLoader, Dataset

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.road_lidar_plane import HybridRoadLiDARPlane
from models.road_defect_cnn import CustomRoadDefectCNN, FocalLoss

LIDAR_6CLASSES = [
    "clean_road",
    "fresh_road",
    "plain_road",
    "cracked",
    "semi_broken",
    "fully_broken",
]
LIDAR_CLASS_TO_ID = {c: i for i, c in enumerate(LIDAR_6CLASSES)}

# Mapping from existing 6-class taxonomy in classification_6class_splits.json
LEGACY_TO_LIDAR_CLASS = {
    "clean_road": "clean_road",
    "fresh_road": "fresh_road",
    "plain_road": "plain_road",
    "longitudinal_crack": "cracked",
    "transverse_crack": "cracked",
    "alligator_crack": "cracked",
    "semi_broken": "semi_broken",
    "pothole": "fully_broken",
    "fully_broken": "fully_broken",
}

CACHE_DIR = ROOT_DIR / "datasets" / "prepared" / "lidar_residuals"
CACHE_DIR.mkdir(parents=True, exist_ok=True)


def residual_cache_path(img_path: str) -> Path:
    h = hashlib.md5(img_path.lower().encode("utf-8")).hexdigest()[:16]
    return CACHE_DIR / f"{h}.npy"


def precompute_plane_residuals(
    records: List[Dict[str, Any]],
    lidar: HybridRoadLiDARPlane,
    cache_size: int = 128,
    max_items: int = 200,
) -> int:
    """Precompute and cache normalized RANSAC plane_residual maps for RGB-D training."""
    computed = 0
    for rec in records[:max_items]:
        img_path = rec["path"]
        out_p = residual_cache_path(img_path)
        if out_p.exists():
            continue
        bgr = cv2.imread(img_path)
        if bgr is None:
            continue
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        h, w = rgb.shape[:2]
        # Lower 65% road prior for fast offline dataset precomputation
        road_mask = np.zeros((h, w), dtype=np.uint8)
        road_mask[int(h * 0.35):, :] = 1
        res = lidar.analyze(rgb, road_mask, max_export_points=10)
        res_small = cv2.resize(res["plane_residual_norm"], (cache_size, cache_size), interpolation=cv2.INTER_AREA)
        np.save(out_p, res_small.astype(np.float16))
        computed += 1
    return computed


class RGBDRoadDataset(Dataset):
    """4-channel RGB-D Dataset: `[R, G, B, Plane_Residual]` with automatic residual cache lookup."""

    def __init__(self, records: List[Dict[str, Any]], img_size: int = 128) -> None:
        self.records = records
        self.img_size = img_size
        self.mean = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(3, 1, 1)
        self.std = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(3, 1, 1)

    def __len__(self) -> int:
        return len(self.records)

    def __getitem__(self, idx: int) -> Tuple[torch.Tensor, int]:
        rec = self.records[idx]
        im = Image.open(rec["path"]).convert("RGB").resize((self.img_size, self.img_size), Image.BILINEAR)
        rgb = np.asarray(im, dtype=np.float32).transpose(2, 0, 1) / 255.0
        rgb = (rgb - self.mean) / self.std

        cp = residual_cache_path(rec["path"])
        if cp.exists():
            res = np.load(cp).astype(np.float32)
            if res.shape[:2] != (self.img_size, self.img_size):
                res = cv2.resize(res, (self.img_size, self.img_size), interpolation=cv2.INTER_LINEAR)
        else:
            res = np.zeros((self.img_size, self.img_size), dtype=np.float32)

        rgbd = np.concatenate([rgb, res[None, :, :]], axis=0)  # (4, H, W)
        mapped_cls = LEGACY_TO_LIDAR_CLASS.get(rec.get("primary_class", "clean_road"), "clean_road")
        return torch.from_numpy(rgbd), LIDAR_CLASS_TO_ID[mapped_cls]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--precompute-max", type=int, default=60)
    parser.add_argument("--epochs", type=int, default=2)
    parser.add_argument("--img-size", type=int, default=128)
    parser.add_argument("--batch-size", type=int, default=16)
    args = parser.parse_args()

    splits_path = ROOT_DIR / "datasets" / "prepared" / "classification_6class_splits.json"
    data = json.loads(splits_path.read_text(encoding="utf-8"))
    train_recs = data["splits"]["train"][:args.precompute_max]
    val_recs = data["splits"]["val"][:max(16, args.precompute_max // 4)]

    lidar = HybridRoadLiDARPlane(device="cpu")
    n_new = precompute_plane_residuals(train_recs + val_recs, lidar, cache_size=args.img_size, max_items=len(train_recs) + len(val_recs))
    print(f"Cached {n_new} new RANSAC plane_residual maps in {CACHE_DIR}")

    model = CustomRoadDefectCNN(num_classes=len(LIDAR_6CLASSES), in_channels=4)
    legacy_ck = ROOT_DIR / "checkpoints" / "backups" / "best_defect_cnn_10k.pth"
    if legacy_ck.exists():
        ck = torch.load(legacy_ck, map_location="cpu", weights_only=False)
        model.load_compatible_3ch_checkpoint(ck["model_state_dict"])

    tr_loader = DataLoader(RGBDRoadDataset(train_recs, img_size=args.img_size), batch_size=args.batch_size, shuffle=True)
    va_loader = DataLoader(RGBDRoadDataset(val_recs, img_size=args.img_size), batch_size=args.batch_size, shuffle=False)

    loss_fn = FocalLoss(alpha=0.25, gamma=2.0)
    opt = torch.optim.AdamW(model.parameters(), lr=8e-4, weight_decay=1e-2)

    for ep in range(1, args.epochs + 1):
        model.train()
        loss_sum, nb = 0.0, 0
        for x4, y in tr_loader:
            opt.zero_grad()
            loss = loss_fn(model(x4), y)
            loss.backward()
            opt.step()
            loss_sum += float(loss.item())
            nb += 1
        model.eval()
        correct, total = 0, 0
        with torch.inference_mode():
            for x4, y in va_loader:
                preds = model(x4).argmax(dim=1)
                correct += int((preds == y).sum().item())
                total += len(y)
        print(f"  [RGB-D 6-Class] Ep {ep}/{args.epochs} | loss={loss_sum/max(1,nb):.4f} | val_acc={correct/max(1,total):.4f}")

    out_ck = ROOT_DIR / "checkpoints" / "classification" / "custom_defect_cnn_rgbd_6class.pth"
    out_ck.parent.mkdir(parents=True, exist_ok=True)
    torch.save({
        "architecture": "CustomRoadDefectCNN_RGBD",
        "in_channels": 4,
        "num_classes": len(LIDAR_6CLASSES),
        "classes": LIDAR_6CLASSES,
        "img_size": args.img_size,
        "model_state_dict": model.state_dict(),
    }, out_ck)
    print(f"Saved RGB-D checkpoint to {out_ck}")


if __name__ == "__main__":
    main()
