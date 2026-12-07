"""
RoadHealth AI — Phase 5C: Stage 3 Pixel-Level Segmentation Comparison (Zero YOLO).

Trains and benchmarks all 3 new segmentation architectures from the downloaded GitHub
repositories against the existing custom U-Net on identical leak-free splits:
  1. ResNet34UNet       (adapted from `third_party/crack-detection`, ImageNet ResNet34 encoder)
  2. DFFSegFormerAdapter(adapted from `third_party/DFF-SegFormer`, SegFormer-B0 + FFM-Lite)
  3. RoadSegNet         (adapted from `third_party/pothole-segmentation`, MaxPool/MaxUnpool SegNet)

Uses Focal + BCE + Dice loss, realistic road augmentations, validation threshold tuning,
saves best-val-IoU checkpoints in `checkpoints/segmentation/`, and saves side-by-side
visual comparison grids in `reports/visual_comparisons/seg_comparison_*.png`.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import cv2
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import DataLoader, Dataset

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from models.segmentation.architectures import build_segmentation_model
from models.segmentation.unet import UNet
from training.evaluation.evaluate_baselines import synthesize_refined_pseudo_mask

torch.set_num_threads(min(12, os.cpu_count() or 8))

PREPARED_DIR = ROOT_DIR / "datasets" / "prepared"
CKPT_DIR = ROOT_DIR / "checkpoints" / "segmentation"
REPORTS_DIR = ROOT_DIR / "reports"
VIS_DIR = REPORTS_DIR / "visual_comparisons"
CKPT_DIR.mkdir(parents=True, exist_ok=True)
VIS_DIR.mkdir(parents=True, exist_ok=True)


def seed_everything(seed: int = 42) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)


class RoadSegmentationDataset(Dataset):
    def __init__(self, records: List[Dict[str, Any]], img_size: int = 192, is_train: bool = True) -> None:
        self.records = records
        self.img_size = img_size
        self.is_train = is_train
        self.mean = torch.tensor([0.485, 0.456, 0.406]).view(3, 1, 1)
        self.std = torch.tensor([0.229, 0.224, 0.225]).view(3, 1, 1)

    def __len__(self) -> int:
        return len(self.records)

    def __getitem__(self, idx: int) -> Tuple[torch.Tensor, torch.Tensor]:
        rec = self.records[idx]
        bgr = cv2.imread(rec["path"])
        if bgr is None:
            bgr = np.zeros((self.img_size, self.img_size, 3), dtype=np.uint8)
            mask = np.zeros((self.img_size, self.img_size), dtype=np.uint8)
        else:
            mask = synthesize_refined_pseudo_mask(bgr, rec["boxes"], rec["labels"])

        bgr_r = cv2.resize(bgr, (self.img_size, self.img_size), interpolation=cv2.INTER_LINEAR)
        mask_r = cv2.resize(mask, (self.img_size, self.img_size), interpolation=cv2.INTER_NEAREST)

        if self.is_train:
            if random.random() < 0.5:
                bgr_r = cv2.flip(bgr_r, 1)
                mask_r = cv2.flip(mask_r, 1)
            if random.random() < 0.5:
                alpha = random.uniform(0.80, 1.22)
                beta = random.uniform(-16, 16)
                bgr_r = np.clip(bgr_r.astype(np.float32) * alpha + beta, 0, 255).astype(np.uint8)

        rgb = cv2.cvtColor(bgr_r, cv2.COLOR_BGR2RGB)
        img_t = (torch.from_numpy(rgb.transpose(2, 0, 1)).float() / 255.0 - self.mean) / self.std
        mask_t = torch.from_numpy((mask_r > 0).astype(np.float32)).unsqueeze(0)
        return img_t, mask_t


class FocalBCEDiceLoss(nn.Module):
    def __init__(self, pos_weight: float = 2.5, smooth: float = 1e-5) -> None:
        super().__init__()
        self.register_buffer("pos_weight", torch.tensor([pos_weight], dtype=torch.float32))
        self.smooth = smooth

    def forward(self, logits: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
        bce = F.binary_cross_entropy_with_logits(logits, targets, pos_weight=self.pos_weight.to(logits.device))
        probs = torch.sigmoid(logits)
        pt = torch.where(targets > 0.5, probs, 1.0 - probs)
        focal = (((1.0 - pt) ** 2.0) * F.binary_cross_entropy_with_logits(logits, targets, reduction="none")).mean()
        inter = (probs * targets).sum(dim=(1, 2, 3))
        union = probs.sum(dim=(1, 2, 3)) + targets.sum(dim=(1, 2, 3))
        dice_loss = (1.0 - (2.0 * inter + self.smooth) / (union + self.smooth)).mean()
        return 0.35 * bce + 0.25 * focal + 0.40 * dice_loss


@torch.inference_mode()
def evaluate_segmenter(model: nn.Module, loader: DataLoader, threshold: float = 0.5, measure_ms: bool = False, img_size: int = 192) -> Dict[str, Any]:
    model.eval()
    ious, dices, precs, recs, accs = [], [], [], [], []
    for x, y in loader:
        probs = torch.sigmoid(model(x))
        preds = (probs >= threshold).float()
        for pr, gt in zip(preds, y):
            tp = float(((pr == 1) & (gt == 1)).sum().item())
            fp = float(((pr == 1) & (gt == 0)).sum().item())
            fn = float(((pr == 0) & (gt == 1)).sum().item())
            tn = float(((pr == 0) & (gt == 0)).sum().item())
            ious.append((tp + 1e-6) / (tp + fp + fn + 1e-6))
            dices.append((2 * tp + 1e-6) / (2 * tp + fp + fn + 1e-6))
            precs.append((tp + 1e-6) / (tp + fp + 1e-6))
            recs.append((tp + 1e-6) / (tp + fn + 1e-6))
            accs.append((tp + tn) / max(1.0, tp + tn + fp + fn))

    res = {
        "n_samples": len(ious),
        "threshold": threshold,
        "iou": round(float(np.mean(ious)), 4),
        "dice": round(float(np.mean(dices)), 4),
        "precision": round(float(np.mean(precs)), 4),
        "recall": round(float(np.mean(recs)), 4),
        "pixel_accuracy": round(float(np.mean(accs)), 4),
    }
    if measure_ms:
        dummy = torch.randn(1, 3, img_size, img_size)
        for _ in range(2):
            _ = model(dummy)
        times = []
        for _ in range(15):
            t0 = time.perf_counter()
            _ = model(dummy)
            times.append((time.perf_counter() - t0) * 1000.0)
        res["avg_cpu_ms"] = round(float(np.mean(times)), 2)
    return res


def train_one_arch(
    arch: str,
    train_recs: List[Dict[str, Any]],
    val_recs: List[Dict[str, Any]],
    test_recs: List[Dict[str, Any]],
    epochs: int = 5,
    img_size: int = 192,
    batch_size: int = 8,
) -> Tuple[Dict[str, Any], nn.Module, float]:
    print(f"\n=== Training Stage 3 Segmentation: {arch} (train={len(train_recs)}, val={len(val_recs)}, epochs={epochs}, img={img_size}) ===")
    t0 = time.time()
    model = build_segmentation_model(arch, pretrained=True)

    train_loader = DataLoader(RoadSegmentationDataset(train_recs, img_size, is_train=True), batch_size=batch_size, shuffle=True, num_workers=0)
    val_loader = DataLoader(RoadSegmentationDataset(val_recs, img_size, is_train=False), batch_size=batch_size, shuffle=False, num_workers=0)
    test_loader = DataLoader(RoadSegmentationDataset(test_recs, img_size, is_train=False), batch_size=batch_size, shuffle=False, num_workers=0)

    criterion = FocalBCEDiceLoss(pos_weight=2.5)
    lr = 8e-4 if arch != "dff_segformer" else 5e-4
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)

    best_iou = -1.0
    ckpt_path = CKPT_DIR / f"{arch}_best.pth"
    history = []

    for ep in range(1, epochs + 1):
        model.train()
        loss_sum, nb = 0.0, 0
        for x, y in train_loader:
            optimizer.zero_grad()
            logits = model(x)
            loss = criterion(logits, y)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            optimizer.step()
            loss_sum += float(loss.item())
            nb += 1
        scheduler.step()

        vm = evaluate_segmenter(model, val_loader, threshold=0.5)
        avg_loss = round(loss_sum / max(1, nb), 4)
        history.append({"epoch": ep, "train_loss": avg_loss, "val_iou": vm["iou"], "val_dice": vm["dice"]})
        print(f"  [{arch}] Ep {ep}/{epochs} | loss={avg_loss:.4f} | val_iou={vm['iou']:.4f} | val_dice={vm['dice']:.4f}")

        if vm["iou"] > best_iou:
            best_iou = vm["iou"]
            torch.save(
                {
                    "architecture": arch,
                    "img_size": img_size,
                    "epoch": ep,
                    "best_val_iou": best_iou,
                    "val_metrics": vm,
                    "history": history,
                    "config": {"epochs": epochs, "batch_size": batch_size, "lr": lr, "loss": "FocalBCEDiceLoss", "seed": 42},
                    "model_state_dict": model.state_dict(),
                },
                ckpt_path,
            )

    best_ck = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    model.load_state_dict(best_ck["model_state_dict"])

    # Tune threshold on val set
    best_thr, best_t_iou = 0.5, -1.0
    for thr in (0.35, 0.45, 0.50, 0.55, 0.65):
        vm = evaluate_segmenter(model, val_loader, threshold=thr)
        if vm["iou"] > best_t_iou:
            best_t_iou = vm["iou"]
            best_thr = thr

    test_m = evaluate_segmenter(model, test_loader, threshold=best_thr, measure_ms=True, img_size=img_size)
    best_ck["optimal_threshold"] = best_thr
    best_ck["test_metrics"] = test_m
    best_ck["training_seconds"] = round(time.time() - t0, 2)
    torch.save(best_ck, ckpt_path)
    print(f"  [{arch}] Test IoU={test_m['iou']:.4f} | Dice={test_m['dice']:.4f} | P={test_m['precision']:.4f} | R={test_m['recall']:.4f} | CPU={test_m['avg_cpu_ms']}ms")

    return {"checkpoint": str(ckpt_path), "optimal_threshold": best_thr, "training_seconds": best_ck["training_seconds"], "history": history, "test_metrics": test_m}, model, best_thr


@torch.inference_mode()
def save_visual_comparisons(
    test_recs: List[Dict[str, Any]],
    models_dict: Dict[str, Tuple[nn.Module, float]],
    img_size: int = 192,
    max_imgs: int = 4,
) -> None:
    mean = torch.tensor([0.485, 0.456, 0.406]).view(1, 3, 1, 1)
    std = torch.tensor([0.229, 0.224, 0.225]).view(1, 3, 1, 1)

    def overlay_mask(bgr: np.ndarray, mask: np.ndarray, title: str, color=(0, 60, 255)) -> np.ndarray:
        vis = bgr.copy()
        ov = vis.copy()
        ov[mask > 0] = color
        vis = cv2.addWeighted(vis, 0.65, ov, 0.35, 0)
        cv2.putText(vis, title, (6, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.50, (255, 255, 255), 2, cv2.LINE_AA)
        return vis

    for idx in range(min(max_imgs, len(test_recs))):
        rec = test_recs[idx]
        bgr = cv2.imread(rec["path"])
        if bgr is None:
            continue
        gt_mask = synthesize_refined_pseudo_mask(bgr, rec["boxes"], rec["labels"])
        bgr_r = cv2.resize(bgr, (img_size, img_size))
        gt_r = cv2.resize(gt_mask, (img_size, img_size), interpolation=cv2.INTER_NEAREST)
        rgb = cv2.cvtColor(bgr_r, cv2.COLOR_BGR2RGB)
        t = (torch.from_numpy(rgb.transpose(2, 0, 1)).float().unsqueeze(0) / 255.0 - mean) / std

        panels = [
            overlay_mask(bgr_r, np.zeros_like(gt_r), "Original"),
            overlay_mask(bgr_r, gt_r, "GT Pseudo-Mask", color=(0, 220, 0)),
        ]
        for name, (m, thr) in models_dict.items():
            m.eval()
            prob = torch.sigmoid(m(t)).squeeze().cpu().numpy()
            pm = (prob >= thr).astype(np.uint8)
            panels.append(overlay_mask(bgr_r, pm, name))

        strip = np.hstack(panels)
        cv2.imwrite(str(VIS_DIR / f"seg_comparison_{idx + 1}.png"), strip)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--train-max", type=int, default=320)
    parser.add_argument("--val-max", type=int, default=80)
    parser.add_argument("--test-max", type=int, default=200)
    parser.add_argument("--epochs", type=int, default=5)
    parser.add_argument("--img-size", type=int, default=192)
    args = parser.parse_args()

    seed_everything(42)
    data = json.loads((PREPARED_DIR / "segmentation_splits.json").read_text(encoding="utf-8"))
    train_recs = data["splits"]["train"][:args.train_max]
    val_recs = data["splits"]["val"][:args.val_max]
    test_recs = data["splits"]["test"][:args.test_max]

    results: Dict[str, Any] = {}
    trained_models: Dict[str, Tuple[nn.Module, float]] = {}

    # Load baseline U-Net for side-by-side visual comparison
    base_unet = UNet(in_channels=3, num_classes=1)
    base_ck = ROOT_DIR / "checkpoints" / "backups" / "best_segmenter.pth"
    if base_ck.exists():
        base_unet.load_state_dict(torch.load(base_ck, map_location="cpu", weights_only=False)["model_state_dict"])
        trained_models["Baseline UNet"] = (base_unet, 0.50)

    for arch, label in [("resnet34_unet", "ResNet34-UNet"), ("dff_segformer", "DFF-SegFormer"), ("segnet", "SegNet")]:
        try:
            rep, mod, thr = train_one_arch(arch, train_recs, val_recs, test_recs, epochs=args.epochs, img_size=args.img_size, batch_size=8)
            results[arch] = rep
            trained_models[label] = (mod, thr)
        except Exception as exc:
            print(f"  [ERROR] {arch} failed: {exc}")
            results[arch] = {"error": str(exc)}

    save_visual_comparisons(test_recs, trained_models, img_size=args.img_size, max_imgs=4)
    out_file = REPORTS_DIR / "segmentation_experiments.json"
    out_file.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nSaved segmentation report to {out_file}")


if __name__ == "__main__":
    main()
