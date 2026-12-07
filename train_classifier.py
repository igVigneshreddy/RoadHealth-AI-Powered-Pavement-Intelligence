"""
RoadHealth AI — Step 3: 6-Class CustomRoadDefectCNN Training Script (Pure PyTorch, Zero YOLO).

Features:
  - Mixed-precision training via `torch.amp.autocast` (CUDA float16 + GradScaler / CPU bfloat16)
  - Class-Balanced Focal Loss (gamma=2.0) with label smoothing (0.1) to handle road class imbalance
  - AdamW optimizer (lr=5e-4, weight_decay=1e-2) + CosineAnnealingWarmRestarts scheduler
  - Indian-road multi-scale augmentations from `data/augmentations.py`
  - Optional transfer learning from the 13k-trained 4-class checkpoint (`best_defect_cnn_10k.pth`)
  - Tracks Macro-F1, Accuracy, and per-class Recall; saves best checkpoint by validation Macro-F1
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from sklearn.metrics import f1_score, precision_recall_fscore_support
from torch.utils.data import DataLoader, Dataset, WeightedRandomSampler

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from data.augmentations import build_train_transforms, build_val_transforms
from data.curate_indian_roads import DEFAULT_OUTPUT_MANIFEST, curate_dataset
from models.road_defect_cnn import (
    CustomRoadDefectCNN,
    FocalLoss,
    ROAD_HEALTH_CLASSES,
    RoadHealthMobileNetV3,
    build_stage1b_model,
    count_parameters,
)

LEGACY_4CLASS_CKPT = ROOT_DIR / "models" / "classification" / "best_defect_cnn_10k.pth"
DEFAULT_SAVE_PATH = ROOT_DIR / "models" / "classification" / "best_defect_cnn_6class.pth"


class HardNegativeFocalLoss(nn.Module):
    """
    Intervention 3: Focal Loss (alpha=0.25, gamma=2.0) with a 3x gradient penalty
    on false positives occurring on clean road surfaces (`target == 0` predicted as defect).
    """

    def __init__(
        self,
        alpha: float = 0.25,
        gamma: float = 2.0,
        class_weights: Optional[List[float]] = None,
        label_smoothing: float = 0.05,
        clean_fp_penalty: float = 3.0,
    ) -> None:
        super().__init__()
        self.alpha = float(alpha)
        self.gamma = float(gamma)
        self.label_smoothing = float(label_smoothing)
        self.clean_fp_penalty = float(clean_fp_penalty)
        if class_weights is not None:
            w = torch.tensor(list(class_weights), dtype=torch.float32)
            w = w / w.mean().clamp(min=1e-6)
            self.register_buffer("class_weights", w)
        else:
            self.class_weights = None

    def forward(self, logits: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
        num_classes = logits.size(1)
        log_probs = F.log_softmax(logits, dim=1)
        probs = log_probs.exp()

        with torch.no_grad():
            smooth = torch.full_like(log_probs, self.label_smoothing / max(1, num_classes - 1))
            smooth.scatter_(1, targets.unsqueeze(1), 1.0 - self.label_smoothing)

        focal_mod = (1.0 - probs).clamp(min=1e-6).pow(self.gamma)
        loss_mat = -self.alpha * focal_mod * smooth * log_probs
        if self.class_weights is not None:
            loss_mat = loss_mat * self.class_weights.to(logits.device).unsqueeze(0)

        per_sample = loss_mat.sum(dim=1)
        # Apply 3x gradient penalty when a genuinely clean road (class 0) triggers any defect > 0.30
        with torch.no_grad():
            defect_max_prob = probs[:, 1:].max(dim=1).values
            is_clean_fp = (targets == 0) & (defect_max_prob > 0.30)
            sample_mult = torch.where(
                is_clean_fp,
                torch.full_like(per_sample, self.clean_fp_penalty),
                torch.ones_like(per_sample),
            )
        return (per_sample * sample_mult).mean()


@torch.inference_mode()
def mine_hard_negatives(
    model: nn.Module,
    clean_records: List[Dict[str, Any]],
    transform: Any,
    device: torch.device,
    hard_neg_dir: Path,
    fp_threshold: float = 0.30,
    max_mine: int = 300,
) -> List[Dict[str, Any]]:
    """
    Automated Hard-Negative Mining Loop:
      1. Run inference on clean road images.
      2. Whenever the model predicts any crack/pothole > fp_threshold (0.30),
         save the false-positive patch into `hard_negatives/` and return mined records.
    """
    model.eval()
    hard_neg_dir.mkdir(parents=True, exist_ok=True)
    mined: List[Dict[str, Any]] = []

    for idx, rec in enumerate(clean_records[:max_mine]):
        img_bgr = cv2.imread(rec["image_path"], cv2.IMREAD_COLOR)
        if img_bgr is None:
            continue
        img_rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
        tensor = transform(image=img_rgb)["image"].unsqueeze(0).to(device)
        probs = F.softmax(model(tensor), dim=1).squeeze(0).cpu().numpy()
        max_defect_prob = float(probs[1:].max())
        if max_defect_prob > fp_threshold:
            out_path = hard_neg_dir / f"hn_{idx:04d}_{Path(rec['image_path']).name}"
            if not out_path.exists():
                cv2.imwrite(str(out_path), img_bgr)
            mined.append(
                {
                    "image_path": str(out_path.resolve()),
                    "source": "hard_negative_mined",
                    "class_id": 0,
                    "class_name": "clean_road",
                    "fp_confidence": round(max_defect_prob, 4),
                }
            )
    return mined


class ClassBalancedFocalLoss(nn.Module):
    """
    Class-Balanced Focal Loss with Label Smoothing:
      FL(p_t) = -alpha_c * (1 - p_t)^gamma * log(p_t)
    combined with label smoothing epsilon=0.1 for better calibration on noisy real-world labels.
    """

    def __init__(
        self,
        class_counts: List[int],
        gamma: float = 2.0,
        label_smoothing: float = 0.1,
        beta: float = 0.999,
    ) -> None:
        super().__init__()
        self.gamma = gamma
        self.label_smoothing = label_smoothing
        num_classes = len(class_counts)

        # Effective number of samples weighting (Cui et al., CVPR 2019)
        effective_num = [1.0 - (beta ** max(1, c)) for c in class_counts]
        weights = np.array([(1.0 - beta) / max(1e-8, en) for en in effective_num], dtype=np.float32)
        weights = weights / weights.sum() * num_classes
        self.register_buffer("alpha", torch.tensor(weights, dtype=torch.float32))

    def forward(self, logits: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
        num_classes = logits.size(1)
        log_probs = F.log_softmax(logits, dim=1)
        probs = log_probs.exp()

        # Construct smoothed target distribution
        with torch.no_grad():
            smooth_targets = torch.full_like(log_probs, self.label_smoothing / max(1, num_classes - 1))
            smooth_targets.scatter_(1, targets.unsqueeze(1), 1.0 - self.label_smoothing)

        # Focal modulating factor per class
        focal_weight = (1.0 - probs).clamp(min=1e-6).pow(self.gamma)
        alpha_t = self.alpha.to(logits.device).unsqueeze(0)  # (1, C)

        loss_per_class = -alpha_t * focal_weight * smooth_targets * log_probs
        return loss_per_class.sum(dim=1).mean()


class IndianRoadSixClassDataset(Dataset):
    """PyTorch Dataset backed by the curated 6-class Indian roads manifest."""

    def __init__(self, records: List[Dict[str, Any]], transform: Any) -> None:
        self.records = records
        self.transform = transform

    def __len__(self) -> int:
        return len(self.records)

    def __getitem__(self, idx: int) -> Tuple[torch.Tensor, int]:
        rec = self.records[idx]
        img_bgr = cv2.imread(rec["image_path"], cv2.IMREAD_COLOR)
        if img_bgr is None:
            # Graceful fallback tensor if a disk file was moved
            img_rgb = np.zeros((128, 128, 3), dtype=np.uint8)
        else:
            img_rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)

        tensor = self.transform(image=img_rgb)["image"]
        return tensor, int(rec["class_id"])


def evaluate_model(
    model: nn.Module,
    loader: DataLoader,
    criterion: nn.Module,
    device: torch.device,
    use_amp: bool,
) -> Dict[str, Any]:
    """Compute validation/test loss, Accuracy, Macro-F1, and per-class Precision/Recall/F1."""
    model.eval()
    total_loss = 0.0
    n_samples = 0
    all_preds: List[int] = []
    all_targets: List[int] = []

    amp_device = "cuda" if device.type == "cuda" else "cpu"
    amp_dtype = torch.float16 if device.type == "cuda" else torch.bfloat16

    with torch.inference_mode():
        for images, targets in loader:
            images = images.to(device, non_blocking=True)
            targets = targets.to(device, non_blocking=True)

            if use_amp:
                with torch.amp.autocast(device_type=amp_device, dtype=amp_dtype):
                    logits = model(images)
                    loss = criterion(logits, targets)
            else:
                logits = model(images)
                loss = criterion(logits, targets)

            bs = targets.size(0)
            total_loss += float(loss.item()) * bs
            n_samples += bs
            preds = logits.argmax(dim=1).cpu().tolist()
            all_preds.extend(preds)
            all_targets.extend(targets.cpu().tolist())

    if n_samples == 0:
        return {"loss": 0.0, "accuracy": 0.0, "macro_f1": 0.0, "per_class": {}}

    y_true = np.array(all_targets)
    y_pred = np.array(all_preds)
    acc = float((y_true == y_pred).mean())
    labels = list(range(len(ROAD_HEALTH_CLASSES)))
    prec, rec, f1, sup = precision_recall_fscore_support(
        y_true, y_pred, labels=labels, zero_division=0
    )
    macro_f1 = float(f1_score(y_true, y_pred, labels=labels, average="macro", zero_division=0))

    per_class = {
        ROAD_HEALTH_CLASSES[i]: {
            "precision": round(float(prec[i]), 4),
            "recall": round(float(rec[i]), 4),
            "f1": round(float(f1[i]), 4),
            "support": int(sup[i]),
        }
        for i in labels
    }

    return {
        "loss": round(total_loss / n_samples, 4),
        "accuracy": round(acc, 4),
        "macro_f1": round(macro_f1, 4),
        "per_class": per_class,
    }


def train(
    manifest_path: Path = DEFAULT_OUTPUT_MANIFEST,
    save_path: Path = DEFAULT_SAVE_PATH,
    arch: str = "custom_cnn",
    img_size: int = 128,
    epochs: int = 15,
    batch_size: int = 64,
    lr: float = 5e-4,
    weight_decay: float = 1e-2,
    gamma: float = 2.0,
    label_smoothing: float = 0.1,
    init_from_legacy: bool = True,
    use_amp: bool = True,
    num_workers: int = 0,
    extra_manifests: Optional[List[Path]] = None,
) -> Dict[str, Any]:
    """Run complete PyTorch training loop for 6-class Stage 1B road classifier."""
    if not manifest_path.exists():
        print(f"[Train] Manifest not found at {manifest_path}. Running dataset curation...")
        curate_dataset(output_manifest=manifest_path)

    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    train_recs = list(manifest["splits"]["train"])
    val_recs = list(manifest["splits"]["val"])
    test_recs = list(manifest["splits"]["test"])

    # Optionally merge additional curated/online manifests (e.g., 10k online RDD2022 + local Indian roads)
    if extra_manifests:
        seen_paths = {r["image_path"] for r in train_recs + val_recs + test_recs}
        for em_path in extra_manifests:
            if em_path and Path(em_path).exists():
                with open(em_path, "r", encoding="utf-8") as ef:
                    em = json.load(ef)
                for split_k, target_list in (("train", train_recs), ("val", val_recs), ("test", test_recs)):
                    for rec in em.get("splits", {}).get(split_k, []):
                        if rec["image_path"] not in seen_paths:
                            seen_paths.add(rec["image_path"])
                            target_list.append(rec)
        print(f"[Train] Merged manifests -> Train={len(train_recs):,}, Val={len(val_recs):,}, Test={len(test_recs):,}")

    if not train_recs or not val_recs:
        raise RuntimeError("Curated manifest has empty train or val splits.")

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    if device.type == "cpu":
        # Avoid thread oversubscription when DataLoader workers > 0
        torch.set_num_threads(min(6, os.cpu_count() or 6) if num_workers > 0 else min(12, os.cpu_count() or 8))

    # Compute class counts for Class-Balanced Focal Loss & optional balanced sampler
    counts_map = Counter(int(r["class_id"]) for r in train_recs)
    class_counts = [counts_map.get(i, 0) for i in range(len(ROAD_HEALTH_CLASSES))]

    sample_weights = [1.0 / max(1, counts_map[int(r["class_id"])]) for r in train_recs]
    sampler = WeightedRandomSampler(sample_weights, num_samples=len(train_recs), replacement=True)

    train_ds = IndianRoadSixClassDataset(train_recs, build_train_transforms(img_size))
    val_ds = IndianRoadSixClassDataset(val_recs, build_val_transforms(img_size))
    test_ds = IndianRoadSixClassDataset(test_recs, build_val_transforms(img_size))

    train_loader = DataLoader(
        train_ds,
        batch_size=batch_size,
        sampler=sampler,
        drop_last=(len(train_ds) > batch_size),
        num_workers=num_workers,
        persistent_workers=(num_workers > 0),
        pin_memory=(device.type == "cuda"),
    )
    val_loader = DataLoader(
        val_ds,
        batch_size=batch_size,
        shuffle=False,
        num_workers=num_workers,
        persistent_workers=(num_workers > 0),
        pin_memory=(device.type == "cuda"),
    )
    test_loader = DataLoader(
        test_ds,
        batch_size=batch_size,
        shuffle=False,
        num_workers=num_workers,
        persistent_workers=(num_workers > 0),
        pin_memory=(device.type == "cuda"),
    )

    model = build_stage1b_model(arch=arch, num_classes=len(ROAD_HEALTH_CLASSES), pretrained=True).to(device)
    if isinstance(model, RoadHealthMobileNetV3):
        # Freeze early universal edge/texture blocks (features[:8]) for 3x faster CPU convergence
        for p in model.features[:8].parameters():
            p.requires_grad = False
    arch_name = type(model).__name__
    total_p, train_p = count_parameters(model)
    print(f"[Train] {arch_name} (6-class) on {device} | Params: {total_p:,} (trainable: {train_p:,})", flush=True)
    print(f"[Train] Train={len(train_recs):,}, Val={len(val_recs):,}, Test={len(test_recs):,} | Class counts={class_counts}", flush=True)

    if isinstance(model, CustomRoadDefectCNN) and init_from_legacy and LEGACY_4CLASS_CKPT.exists():
        loaded, total_t = model.load_backbone_from_legacy_4class(LEGACY_4CLASS_CKPT, device=device)
        print(f"[Train] Transferred {loaded}/{total_t} backbone tensors from {LEGACY_4CLASS_CKPT.name}")

    class_weights = manifest.get("class_weights")
    criterion = HardNegativeFocalLoss(
        alpha=0.25,
        gamma=gamma,
        class_weights=class_weights if (class_weights and len(class_weights) == len(ROAD_HEALTH_CLASSES)) else None,
        label_smoothing=label_smoothing,
        clean_fp_penalty=3.0,
    ).to(device)

    optimizer = torch.optim.AdamW(
        [p for p in model.parameters() if p.requires_grad], lr=lr, weight_decay=weight_decay
    )
    scheduler = torch.optim.lr_scheduler.CosineAnnealingWarmRestarts(
        optimizer, T_0=max(2, epochs // 3), T_mult=2, eta_min=1e-6
    )

    amp_device = "cuda" if device.type == "cuda" else "cpu"
    amp_dtype = torch.float16 if device.type == "cuda" else torch.bfloat16
    scaler = torch.amp.GradScaler("cuda", enabled=(use_amp and device.type == "cuda"))

    best_macro_f1 = -1.0
    history: Dict[str, List[float]] = {
        "train_loss": [],
        "val_loss": [],
        "val_accuracy": [],
        "val_macro_f1": [],
    }
    t0 = time.perf_counter()

    for epoch in range(1, epochs + 1):
        model.train()
        ep_loss = 0.0
        ep_samples = 0

        for step, (images, targets) in enumerate(train_loader):
            images = images.to(device, non_blocking=True)
            targets = targets.to(device, non_blocking=True)

            optimizer.zero_grad(set_to_none=True)
            if use_amp:
                with torch.amp.autocast(device_type=amp_device, dtype=amp_dtype):
                    logits = model(images)
                    loss = criterion(logits, targets)
                scaler.scale(loss).backward()
                scaler.unscale_(optimizer)
                torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=2.0)
                scaler.step(optimizer)
                scaler.update()
            else:
                logits = model(images)
                loss = criterion(logits, targets)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=2.0)
                optimizer.step()

            scheduler.step(epoch - 1 + step / max(1, len(train_loader)))
            bs = targets.size(0)
            ep_loss += float(loss.item()) * bs
            ep_samples += bs
            if (step + 1) % 60 == 0 or (step + 1) == len(train_loader):
                print(
                    f"  [Ep {epoch:02d}] step {step + 1:03d}/{len(train_loader):03d} | avg_loss={ep_loss / max(1, ep_samples):.4f}",
                    flush=True,
                )

        train_loss = round(ep_loss / max(1, ep_samples), 4)
        val_metrics = evaluate_model(model, val_loader, criterion, device, use_amp=use_amp)

        history["train_loss"].append(train_loss)
        history["val_loss"].append(val_metrics["loss"])
        history["val_accuracy"].append(val_metrics["accuracy"])
        history["val_macro_f1"].append(val_metrics["macro_f1"])

        recalls_str = " | ".join(
            f"{c[:5]}:{val_metrics['per_class'][c]['recall']:.2f}" for c in ROAD_HEALTH_CLASSES
        )
        print(
            f"Epoch {epoch:02d}/{epochs:02d} | "
            f"train_loss={train_loss:.4f} | val_loss={val_metrics['loss']:.4f} | "
            f"val_acc={val_metrics['accuracy']:.4f} | val_macro_f1={val_metrics['macro_f1']:.4f} | "
            f"recalls=[{recalls_str}]",
            flush=True,
        )

        if val_metrics["macro_f1"] > best_macro_f1:
            best_macro_f1 = val_metrics["macro_f1"]
            save_path.parent.mkdir(parents=True, exist_ok=True)
            torch.save(
                {
                    "architecture": arch_name,
                    "num_classes": len(ROAD_HEALTH_CLASSES),
                    "classes": ROAD_HEALTH_CLASSES,
                    "img_size": img_size,
                    "epoch": epoch,
                    "best_val_macro_f1": best_macro_f1,
                    "val_metrics": val_metrics,
                    "history": history,
                    "model_state_dict": model.state_dict(),
                },
                str(save_path),
            )
            print(f"  -> Saved new best checkpoint ({save_path.name}, Macro-F1={best_macro_f1:.4f})")

    # Final evaluation on held-out test set using best checkpoint
    best_ckpt = torch.load(str(save_path), map_location=device)
    model.load_state_dict(best_ckpt["model_state_dict"])
    test_metrics = evaluate_model(model, test_loader, criterion, device, use_amp=use_amp)
    elapsed = round(time.perf_counter() - t0, 2)

    best_ckpt["test_metrics"] = test_metrics
    best_ckpt["training_seconds"] = elapsed
    torch.save(best_ckpt, str(save_path))

    print(
        f"[Train] Complete in {elapsed}s | Test Acc={test_metrics['accuracy']:.4f} | "
        f"Test Macro-F1={test_metrics['macro_f1']:.4f}"
    )
    return {
        "checkpoint": str(save_path),
        "best_val_macro_f1": best_macro_f1,
        "test_metrics": test_metrics,
        "training_seconds": elapsed,
    }


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Train 6-class CustomRoadDefectCNN for Indian roads.")
    p.add_argument("--manifest", type=Path, default=DEFAULT_OUTPUT_MANIFEST)
    p.add_argument("--extra-manifests", type=Path, nargs="*", default=None)
    p.add_argument("--arch", type=str, default="custom_cnn", choices=["custom_cnn", "mobilenet_v3"])
    p.add_argument("--save-path", type=Path, default=DEFAULT_SAVE_PATH)
    p.add_argument("--img-size", type=int, default=128)
    p.add_argument("--epochs", type=int, default=15)
    p.add_argument("--batch-size", type=int, default=64)
    p.add_argument("--lr", type=float, default=5e-4)
    p.add_argument("--weight-decay", type=float, default=1e-2)
    p.add_argument("--gamma", type=float, default=2.0)
    p.add_argument("--label-smoothing", type=float, default=0.1)
    p.add_argument("--no-legacy-init", action="store_true")
    p.add_argument("--no-amp", action="store_true")
    p.add_argument("--workers", type=int, default=0)
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    train(
        manifest_path=args.manifest,
        save_path=args.save_path,
        arch=args.arch,
        img_size=args.img_size,
        epochs=args.epochs,
        batch_size=args.batch_size,
        lr=args.lr,
        weight_decay=args.weight_decay,
        gamma=args.gamma,
        label_smoothing=args.label_smoothing,
        init_from_legacy=not args.no_legacy_init,
        use_amp=not args.no_amp,
        num_workers=args.workers,
        extra_manifests=args.extra_manifests,
    )
