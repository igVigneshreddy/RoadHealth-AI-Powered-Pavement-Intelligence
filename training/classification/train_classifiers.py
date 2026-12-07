"""
RoadHealth AI — Phase 5A: Stage 1 Classification Training & Benchmarking (Zero YOLO).

Trains and evaluates on the exact same leak-free grouped splits (`datasets/prepared/classification_6class_splits.json`):
  1. Improved `RoadHealthMobileNetV3` (160x160, joint single-label Focal + multi-label BCE loss,
     realistic weather/lighting/compression augmentations, AdamW + CosineAnnealingLR, early stopping)
  2. Meta `DINOv2RoadClassifier` (`dinov2_vits14` frozen backbone + trainable MLP head, 224x224)

Saves:
  - Checkpoints in `checkpoints/classification/`
  - Training logs & test metrics in `reports/classification_experiments.json`
  - Confusion matrix PNGs in `reports/visual_comparisons/`
"""

from __future__ import annotations

import argparse
import io
import json
import os
import random
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Tuple

import cv2
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
import torchvision.transforms.functional as TF
from PIL import Image, ImageEnhance, ImageFilter
from sklearn.metrics import accuracy_score, confusion_matrix, f1_score, precision_recall_fscore_support
from torch.utils.data import DataLoader, Dataset, WeightedRandomSampler

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from models.classification.dinov2_classifier import DINOv2ClassificationHead, DINOv2RoadClassifier
from models.road_defect_cnn import FocalLoss, ROAD_HEALTH_CLASSES, RoadHealthMobileNetV3

torch.set_num_threads(min(12, os.cpu_count() or 8))

PREPARED_DIR = ROOT_DIR / "datasets" / "prepared"
CKPT_DIR = ROOT_DIR / "checkpoints" / "classification"
REPORTS_DIR = ROOT_DIR / "reports"
VIS_DIR = REPORTS_DIR / "visual_comparisons"
CKPT_DIR.mkdir(parents=True, exist_ok=True)
VIS_DIR.mkdir(parents=True, exist_ok=True)


def seed_everything(seed: int = 42) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)


def realistic_road_augment(im: Image.Image) -> Image.Image:
    """Realistic road-condition augmentations (sunlight, shadow, rain/wetness, blur, JPEG)."""
    if random.random() < 0.5:
        im = TF.hflip(im)
    if random.random() < 0.65:
        im = ImageEnhance.Brightness(im).enhance(random.uniform(0.70, 1.30))
    if random.random() < 0.65:
        im = ImageEnhance.Contrast(im).enhance(random.uniform(0.75, 1.30))
    if random.random() < 0.40:
        im = ImageEnhance.Color(im).enhance(random.uniform(0.70, 1.25))
    # Simulated partial shadow gradient
    if random.random() < 0.30:
        arr = np.array(im, dtype=np.float32)
        h, w = arr.shape[:2]
        grad = np.linspace(random.uniform(0.60, 0.85), 1.0, w, dtype=np.float32)[None, :, None]
        if random.random() < 0.5:
            grad = grad[:, ::-1, :]
        arr = np.clip(arr * grad, 0, 255).astype(np.uint8)
        im = Image.fromarray(arr)
    # Mild motion/camera blur
    if random.random() < 0.20:
        im = im.filter(ImageFilter.GaussianBlur(radius=random.uniform(0.4, 1.1)))
    # JPEG compression artifact
    if random.random() < 0.25:
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=random.randint(45, 80))
        buf.seek(0)
        im = Image.open(buf).convert("RGB")
    return im


class RoadClassificationDataset(Dataset):
    def __init__(self, records: List[Dict[str, Any]], img_size: int = 160, is_train: bool = True) -> None:
        self.records = records
        self.img_size = img_size
        self.is_train = is_train
        self.mean = torch.tensor([0.485, 0.456, 0.406]).view(3, 1, 1)
        self.std = torch.tensor([0.229, 0.224, 0.225]).view(3, 1, 1)

    def __len__(self) -> int:
        return len(self.records)

    def __getitem__(self, idx: int) -> Tuple[torch.Tensor, int, torch.Tensor]:
        rec = self.records[idx]
        im = Image.open(rec["path"]).convert("RGB")
        if self.is_train:
            im = realistic_road_augment(im)
        im = im.resize((self.img_size, self.img_size), Image.BILINEAR)
        t = (TF.to_tensor(im) - self.mean) / self.std
        y = int(rec["label"])
        ml = torch.tensor(rec.get("multilabel", [1 if i == y else 0 for i in range(6)]), dtype=torch.float32)
        return t, y, ml


def sample_balanced_subset(records: List[Dict[str, Any]], max_per_class: int, seed: int = 42) -> List[Dict[str, Any]]:
    rng = random.Random(seed)
    by_cls: Dict[int, List[Dict[str, Any]]] = {i: [] for i in range(6)}
    for r in records:
        by_cls[int(r["label"])].append(r)
    out = []
    for cid, items in by_cls.items():
        rng.shuffle(items)
        out.extend(items[:max_per_class])
    rng.shuffle(out)
    return out


def save_confusion_matrix(y_true: List[int], y_pred: List[int], title: str, out_path: Path) -> None:
    cm = confusion_matrix(y_true, y_pred, labels=list(range(6)))
    fig, ax = plt.subplots(figsize=(7.5, 6.2))
    im = ax.imshow(cm, cmap="Blues")
    ax.set_xticks(range(6))
    ax.set_yticks(range(6))
    short = ["clean", "long_crk", "trans_crk", "allig_crk", "pothole", "semi_brk"]
    ax.set_xticklabels(short, rotation=30, ha="right")
    ax.set_yticklabels(short)
    for i in range(6):
        for j in range(6):
            ax.text(j, i, str(cm[i, j]), ha="center", va="center",
                    color="white" if cm[i, j] > cm.max() * 0.5 else "black", fontsize=9)
    ax.set_xlabel("Predicted")
    ax.set_ylabel("Ground Truth")
    ax.set_title(title)
    fig.colorbar(im, ax=ax, fraction=0.046, pad=0.04)
    fig.tight_layout()
    fig.savefig(out_path, dpi=130)
    plt.close(fig)


@torch.inference_mode()
def evaluate_model(model: nn.Module, loader: DataLoader, measure_single_ms: bool = False, img_size: int = 160) -> Dict[str, Any]:
    model.eval()
    y_true, y_pred = [], []
    ml_true_all, ml_pred_all = [], []
    for x, y, ml in loader:
        logits = model(x)
        preds = logits.argmax(dim=1).cpu().numpy()
        ml_probs = torch.sigmoid(logits).cpu().numpy()
        y_true.extend(y.numpy().tolist())
        y_pred.extend(preds.tolist())
        ml_true_all.append(ml.numpy())
        ml_pred_all.append((ml_probs >= 0.45).astype(np.int32))

    ml_true_arr = np.concatenate(ml_true_all, axis=0)
    ml_pred_arr = np.concatenate(ml_pred_all, axis=0)

    p, r, f1, _ = precision_recall_fscore_support(y_true, y_pred, labels=list(range(6)), zero_division=0)
    res: Dict[str, Any] = {
        "n_samples": len(y_true),
        "accuracy": round(float(accuracy_score(y_true, y_pred)), 4),
        "macro_precision": round(float(np.mean(p)), 4),
        "macro_recall": round(float(np.mean(r)), 4),
        "macro_f1": round(float(f1_score(y_true, y_pred, average="macro", zero_division=0)), 4),
        "micro_f1": round(float(f1_score(y_true, y_pred, average="micro", zero_division=0)), 4),
        "multilabel_macro_f1": round(float(f1_score(ml_true_arr, ml_pred_arr, average="macro", zero_division=0)), 4),
        "multilabel_micro_f1": round(float(f1_score(ml_true_arr, ml_pred_arr, average="micro", zero_division=0)), 4),
        "per_class_f1": {ROAD_HEALTH_CLASSES[i]: round(float(f1[i]), 4) for i in range(6)},
        "y_true": y_true,
        "y_pred": y_pred,
    }
    if measure_single_ms:
        dummy = torch.randn(1, 3, img_size, img_size)
        for _ in range(3):
            _ = model(dummy)
        times = []
        for _ in range(25):
            t0 = time.perf_counter()
            _ = model(dummy)
            times.append((time.perf_counter() - t0) * 1000.0)
        res["avg_cpu_ms"] = round(float(np.mean(times)), 2)
    return res


def train_mobilenetv3_improved(
    train_recs: List[Dict[str, Any]],
    val_recs: List[Dict[str, Any]],
    test_recs: List[Dict[str, Any]],
    epochs: int = 8,
    img_size: int = 160,
    batch_size: int = 32,
) -> Dict[str, Any]:
    print(f"\n=== Training Improved RoadHealthMobileNetV3 (train={len(train_recs)}, val={len(val_recs)}, img={img_size}, epochs={epochs}) ===")
    t_start = time.time()
    model = RoadHealthMobileNetV3(num_classes=6, pretrained=True)

    # Class-balanced sampling + inverse-frequency weights
    counts = Counter(int(r["label"]) for r in train_recs)
    class_weights = [len(train_recs) / max(1, 6 * counts.get(i, 1)) for i in range(6)]
    sample_weights = [1.0 / max(1, counts[int(r["label"])]) for r in train_recs]
    sampler = WeightedRandomSampler(sample_weights, num_samples=len(train_recs), replacement=True)

    train_loader = DataLoader(RoadClassificationDataset(train_recs, img_size, is_train=True), batch_size=batch_size, sampler=sampler, num_workers=0)
    val_loader = DataLoader(RoadClassificationDataset(val_recs, img_size, is_train=False), batch_size=batch_size, shuffle=False, num_workers=0)
    test_loader = DataLoader(RoadClassificationDataset(test_recs, img_size, is_train=False), batch_size=batch_size, shuffle=False, num_workers=0)

    focal_ce = FocalLoss(alpha=0.25, gamma=2.0, class_weights=class_weights, label_smoothing=0.05)
    bce_ml = nn.BCEWithLogitsLoss()

    # Freeze early features for epochs 1-2, then unfreeze top blocks for fine-tuning
    for p in model.features.parameters():
        p.requires_grad = False
    optimizer = torch.optim.AdamW(model.head.parameters(), lr=1.2e-3, weight_decay=1e-2)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)

    best_f1 = -1.0
    best_path = CKPT_DIR / "mobilenetv3_improved.pth"
    history = []
    patience, no_improve = 3, 0

    for ep in range(1, epochs + 1):
        if ep == 3:
            # Unfreeze upper MobileNetV3 blocks (layers 9..end) for domain adaptation
            for idx, layer in enumerate(model.features):
                if idx >= 9:
                    for p in layer.parameters():
                        p.requires_grad = True
            optimizer = torch.optim.AdamW(
                [
                    {"params": [p for p in model.features.parameters() if p.requires_grad], "lr": 2.5e-4},
                    {"params": model.head.parameters(), "lr": 6e-4},
                ],
                weight_decay=1e-2,
            )
            scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=max(1, epochs - ep + 1))

        model.train()
        running_loss = 0.0
        n_batches = 0
        for x, y, ml in train_loader:
            optimizer.zero_grad()
            logits = model(x)
            loss = 0.70 * focal_ce(logits, y) + 0.30 * bce_ml(logits, ml)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            optimizer.step()
            running_loss += float(loss.item())
            n_batches += 1
        scheduler.step()

        val_m = evaluate_model(model, val_loader)
        avg_loss = round(running_loss / max(1, n_batches), 4)
        history.append({"epoch": ep, "train_loss": avg_loss, "val_acc": val_m["accuracy"], "val_macro_f1": val_m["macro_f1"], "val_ml_f1": val_m["multilabel_macro_f1"]})
        print(f"  [MobileNetV3] Ep {ep}/{epochs} | loss={avg_loss:.4f} | val_acc={val_m['accuracy']:.4f} | val_macro_f1={val_m['macro_f1']:.4f} | val_ml_f1={val_m['multilabel_macro_f1']:.4f}")

        if val_m["macro_f1"] > best_f1:
            best_f1 = val_m["macro_f1"]
            no_improve = 0
            torch.save(
                {
                    "architecture": "RoadHealthMobileNetV3",
                    "num_classes": 6,
                    "classes": ROAD_HEALTH_CLASSES,
                    "img_size": img_size,
                    "epoch": ep,
                    "best_val_macro_f1": best_f1,
                    "val_metrics": {k: v for k, v in val_m.items() if k not in ("y_true", "y_pred")},
                    "history": history,
                    "config": {"epochs": epochs, "batch_size": batch_size, "img_size": img_size, "loss": "0.7*FocalCE + 0.3*BCE_Multilabel", "seed": 42},
                    "model_state_dict": model.state_dict(),
                },
                best_path,
            )
        else:
            no_improve += 1
            if no_improve >= patience and ep >= 4:
                print(f"  [MobileNetV3] Early stopping at epoch {ep}.")
                break

    # Reload best and evaluate on test
    best_ckpt = torch.load(best_path, map_location="cpu", weights_only=False)
    model.load_state_dict(best_ckpt["model_state_dict"])
    test_m = evaluate_model(model, test_loader, measure_single_ms=True, img_size=img_size)
    save_confusion_matrix(test_m["y_true"], test_m["y_pred"], "Improved RoadHealthMobileNetV3 (Test)", VIS_DIR / "cm_mobilenetv3_improved.png")
    test_clean = {k: v for k, v in test_m.items() if k not in ("y_true", "y_pred")}
    best_ckpt["test_metrics"] = test_clean
    best_ckpt["training_seconds"] = round(time.time() - t_start, 2)
    torch.save(best_ckpt, best_path)
    return {"checkpoint": str(best_path), "training_seconds": best_ckpt["training_seconds"], "history": history, "test_metrics": test_clean}


def train_dinov2_classifier(
    train_recs: List[Dict[str, Any]],
    val_recs: List[Dict[str, Any]],
    test_recs: List[Dict[str, Any]],
    epochs: int = 25,
    img_size: int = 224,
    batch_size: int = 32,
) -> Dict[str, Any]:
    print(f"\n=== Training Meta DINOv2 (dinov2_vits14) + MLP Head (train={len(train_recs)}, val={len(val_recs)}, img={img_size}) ===")
    t_start = time.time()
    model = DINOv2RoadClassifier(backbone_name="dinov2_vits14", num_classes=6, pretrained=True, freeze_backbone=True)

    def extract_split(recs: List[Dict[str, Any]], tag: str) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        ds = RoadClassificationDataset(recs, img_size=img_size, is_train=False)
        dl = DataLoader(ds, batch_size=batch_size, shuffle=False, num_workers=0)
        feats, ys, mls = [], [], []
        t0 = time.time()
        with torch.inference_mode():
            for x, y, ml in dl:
                feats.append(model.extract_features(x))
                ys.append(y)
                mls.append(ml)
        print(f"  [DINOv2] Extracted {tag} features ({len(recs)} imgs) in {time.time()-t0:.1f}s")
        return torch.cat(feats, dim=0), torch.cat(ys, dim=0), torch.cat(mls, dim=0)

    tr_f, tr_y, tr_ml = extract_split(train_recs, "train")
    va_f, va_y, va_ml = extract_split(val_recs, "val")
    te_f, te_y, te_ml = extract_split(test_recs, "test")

    counts = Counter(tr_y.numpy().tolist())
    class_weights = [len(tr_y) / max(1, 6 * counts.get(i, 1)) for i in range(6)]
    focal_ce = FocalLoss(alpha=0.25, gamma=2.0, class_weights=class_weights, label_smoothing=0.05)
    bce_ml = nn.BCEWithLogitsLoss()

    head = model.head
    opt = torch.optim.AdamW(head.parameters(), lr=1.5e-3, weight_decay=2e-2)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)

    best_f1 = -1.0
    best_state = None
    history = []
    n_tr = len(tr_y)

    for ep in range(1, epochs + 1):
        head.train()
        perm = torch.randperm(n_tr)
        loss_sum, nb = 0.0, 0
        for i in range(0, n_tr, 64):
            idx = perm[i:i + 64]
            opt.zero_grad()
            logits = head(tr_f[idx])
            loss = 0.70 * focal_ce(logits, tr_y[idx]) + 0.30 * bce_ml(logits, tr_ml[idx])
            loss.backward()
            opt.step()
            loss_sum += float(loss.item())
            nb += 1
        sched.step()

        head.eval()
        with torch.inference_mode():
            v_logits = head(va_f)
            v_preds = v_logits.argmax(dim=1).numpy()
            v_acc = float(accuracy_score(va_y.numpy(), v_preds))
            v_f1 = float(f1_score(va_y.numpy(), v_preds, average="macro", zero_division=0))
        history.append({"epoch": ep, "train_loss": round(loss_sum / max(1, nb), 4), "val_acc": round(v_acc, 4), "val_macro_f1": round(v_f1, 4)})
        if v_f1 > best_f1:
            best_f1 = v_f1
            best_state = {k: v.clone() for k, v in head.state_dict().items()}
        if ep in (1, 5, 10, 15, 20, epochs):
            print(f"  [DINOv2 Head] Ep {ep}/{epochs} | loss={loss_sum/max(1,nb):.4f} | val_acc={v_acc:.4f} | val_macro_f1={v_f1:.4f}")

    head.load_state_dict(best_state)
    head.eval()
    with torch.inference_mode():
        t_logits = head(te_f)
        t_preds = t_logits.argmax(dim=1).numpy().tolist()
        t_ml_preds = (torch.sigmoid(t_logits).numpy() >= 0.45).astype(np.int32)
        t_true = te_y.numpy().tolist()

    # Measure real single-image end-to-end CPU latency (backbone + head)
    dummy = torch.randn(1, 3, img_size, img_size)
    with torch.inference_mode():
        for _ in range(2):
            _ = model(dummy)
        times = []
        for _ in range(15):
            t0 = time.perf_counter()
            _ = model(dummy)
            times.append((time.perf_counter() - t0) * 1000.0)
    avg_ms = round(float(np.mean(times)), 2)

    p, r, f1, _ = precision_recall_fscore_support(t_true, t_preds, labels=list(range(6)), zero_division=0)
    test_clean = {
        "n_samples": len(t_true),
        "accuracy": round(float(accuracy_score(t_true, t_preds)), 4),
        "macro_precision": round(float(np.mean(p)), 4),
        "macro_recall": round(float(np.mean(r)), 4),
        "macro_f1": round(float(f1_score(t_true, t_preds, average="macro", zero_division=0)), 4),
        "micro_f1": round(float(f1_score(t_true, t_preds, average="micro", zero_division=0)), 4),
        "multilabel_macro_f1": round(float(f1_score(te_ml.numpy(), t_ml_preds, average="macro", zero_division=0)), 4),
        "multilabel_micro_f1": round(float(f1_score(te_ml.numpy(), t_ml_preds, average="micro", zero_division=0)), 4),
        "per_class_f1": {ROAD_HEALTH_CLASSES[i]: round(float(f1[i]), 4) for i in range(6)},
        "avg_cpu_ms": avg_ms,
    }
    save_confusion_matrix(t_true, t_preds, "Meta DINOv2 ViT-S/14 + Head (Test)", VIS_DIR / "cm_dinov2_vits14.png")

    best_path = CKPT_DIR / "dinov2_vits14_head.pth"
    torch.save(
        {
            "architecture": "DINOv2RoadClassifier",
            "backbone_name": "dinov2_vits14",
            "num_classes": 6,
            "classes": ROAD_HEALTH_CLASSES,
            "img_size": img_size,
            "best_val_macro_f1": round(best_f1, 4),
            "test_metrics": test_clean,
            "training_seconds": round(time.time() - t_start, 2),
            "head_state_dict": best_state,
        },
        best_path,
    )
    print(f"  [DINOv2] Test Acc={test_clean['accuracy']:.4f} | Macro-F1={test_clean['macro_f1']:.4f} | CPU={avg_ms}ms")
    return {"checkpoint": str(best_path), "training_seconds": round(time.time() - t_start, 2), "history": history, "test_metrics": test_clean}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--train-per-class", type=int, default=260)
    parser.add_argument("--val-per-class", type=int, default=60)
    parser.add_argument("--test-max", type=int, default=600)
    parser.add_argument("--epochs-mnet", type=int, default=6)
    parser.add_argument("--epochs-dino", type=int, default=25)
    args = parser.parse_args()

    seed_everything(42)
    data = json.loads((PREPARED_DIR / "classification_6class_splits.json").read_text(encoding="utf-8"))
    train_recs = sample_balanced_subset(data["splits"]["train"], max_per_class=args.train_per_class, seed=42)
    val_recs = sample_balanced_subset(data["splits"]["val"], max_per_class=args.val_per_class, seed=42)
    test_recs = data["splits"]["test"][:args.test_max]

    results: Dict[str, Any] = {}
    results["mobilenetv3_improved"] = train_mobilenetv3_improved(
        train_recs, val_recs, test_recs, epochs=args.epochs_mnet, img_size=160, batch_size=32
    )
    try:
        results["dinov2_vits14"] = train_dinov2_classifier(
            train_recs, val_recs, test_recs, epochs=args.epochs_dino, img_size=224, batch_size=32
        )
    except Exception as exc:
        print(f"  [WARN] DINOv2 experiment failed: {exc}")
        results["dinov2_vits14"] = {"error": str(exc)}

    out_file = REPORTS_DIR / "classification_experiments.json"
    out_file.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nSaved classification report to {out_file}")


if __name__ == "__main__":
    main()
