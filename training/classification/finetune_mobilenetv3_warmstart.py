"""
RoadHealth AI — Warm-Start Fine-Tuning of RoadHealthMobileNetV3 (Joint Multi-Class + Multi-Label).

Warm-starts from `checkpoints/backups/best_defect_cnn_6class.pth` (which already trained on
14.7k road images) and fine-tunes with:
  - Higher resolution (144x144)
  - Joint 0.70*FocalCE (class-balanced) + 0.30*BCEWithLogitsLoss (multi-label co-occurrence)
  - Realistic road-condition augmentations
  - CosineAnnealingLR + gradient clipping + early stopping
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

import torch
import torch.nn as nn
from torch.utils.data import DataLoader, WeightedRandomSampler

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from models.road_defect_cnn import FocalLoss, ROAD_HEALTH_CLASSES, RoadHealthMobileNetV3
from training.classification.train_classifiers import (
    CKPT_DIR,
    PREPARED_DIR,
    REPORTS_DIR,
    VIS_DIR,
    RoadClassificationDataset,
    evaluate_model,
    sample_balanced_subset,
    save_confusion_matrix,
    seed_everything,
)

torch.set_num_threads(min(12, os.cpu_count() or 8))


def main() -> None:
    seed_everything(42)
    t_start = time.time()
    data = json.loads((PREPARED_DIR / "classification_6class_splits.json").read_text(encoding="utf-8"))
    train_recs = sample_balanced_subset(data["splits"]["train"], max_per_class=400, seed=42)
    val_recs = sample_balanced_subset(data["splits"]["val"], max_per_class=80, seed=42)
    test_recs = data["splits"]["test"][:600]

    img_size = 144
    epochs = 4
    batch_size = 32

    model = RoadHealthMobileNetV3(num_classes=6, pretrained=False)
    backup_ck = ROOT_DIR / "checkpoints" / "backups" / "best_defect_cnn_6class.pth"
    ck = torch.load(backup_ck, map_location="cpu", weights_only=False)
    model.load_state_dict(ck["model_state_dict"], strict=True)
    print(f"Warm-started RoadHealthMobileNetV3 from {backup_ck.name} | train={len(train_recs)} val={len(val_recs)} test={len(test_recs)}", flush=True)

    counts = Counter(int(r["label"]) for r in train_recs)
    class_weights = [len(train_recs) / max(1, 6 * counts.get(i, 1)) for i in range(6)]
    sample_weights = [1.0 / max(1, counts[int(r["label"])]) for r in train_recs]
    sampler = WeightedRandomSampler(sample_weights, num_samples=len(train_recs), replacement=True)

    train_loader = DataLoader(RoadClassificationDataset(train_recs, img_size, is_train=True), batch_size=batch_size, sampler=sampler, num_workers=0)
    val_loader = DataLoader(RoadClassificationDataset(val_recs, img_size, is_train=False), batch_size=batch_size, shuffle=False, num_workers=0)
    test_loader = DataLoader(RoadClassificationDataset(test_recs, img_size, is_train=False), batch_size=batch_size, shuffle=False, num_workers=0)

    focal_ce = FocalLoss(alpha=0.25, gamma=2.0, class_weights=class_weights, label_smoothing=0.05)
    bce_ml = nn.BCEWithLogitsLoss()

    # Freeze lower features (0..7) for fast CPU adaptation; fine-tune upper blocks + head
    for idx, layer in enumerate(model.features):
        if idx < 8:
            for p in layer.parameters():
                p.requires_grad = False

    opt = torch.optim.AdamW(
        [
            {"params": [p for p in model.features.parameters() if p.requires_grad], "lr": 1.2e-4},
            {"params": model.head.parameters(), "lr": 3.0e-4},
        ],
        weight_decay=1e-2,
    )
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)

    best_f1 = -1.0
    best_path = CKPT_DIR / "mobilenetv3_warmstart_improved.pth"
    history = []

    for ep in range(1, epochs + 1):
        model.train()
        loss_sum, nb = 0.0, 0
        for x, y, ml in train_loader:
            opt.zero_grad()
            logits = model(x)
            loss = 0.72 * focal_ce(logits, y) + 0.28 * bce_ml(logits, ml)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            opt.step()
            loss_sum += float(loss.item())
            nb += 1
        sched.step()

        vm = evaluate_model(model, val_loader)
        avg_loss = round(loss_sum / max(1, nb), 4)
        history.append({"epoch": ep, "train_loss": avg_loss, "val_acc": vm["accuracy"], "val_macro_f1": vm["macro_f1"], "val_ml_f1": vm["multilabel_macro_f1"]})
        print(f"  [MobileNetV3-WS] Ep {ep}/{epochs} | loss={avg_loss:.4f} | val_acc={vm['accuracy']:.4f} | val_macro_f1={vm['macro_f1']:.4f} | val_ml_f1={vm['multilabel_macro_f1']:.4f}", flush=True)

        if vm["macro_f1"] > best_f1:
            best_f1 = vm["macro_f1"]
            torch.save(
                {
                    "architecture": "RoadHealthMobileNetV3",
                    "num_classes": 6,
                    "classes": ROAD_HEALTH_CLASSES,
                    "img_size": img_size,
                    "epoch": ep,
                    "best_val_macro_f1": best_f1,
                    "val_metrics": {k: v for k, v in vm.items() if k not in ("y_true", "y_pred")},
                    "history": history,
                    "config": {"warm_start": str(backup_ck), "epochs": epochs, "batch_size": batch_size, "img_size": img_size, "loss": "0.72*FocalCE + 0.28*BCE_Multilabel", "seed": 42},
                    "model_state_dict": model.state_dict(),
                },
                best_path,
            )

    best_ck = torch.load(best_path, map_location="cpu", weights_only=False)
    model.load_state_dict(best_ck["model_state_dict"])
    tm = evaluate_model(model, test_loader, measure_single_ms=True, img_size=img_size)
    save_confusion_matrix(tm["y_true"], tm["y_pred"], "Improved MobileNetV3 (Warm-Start, Test)", VIS_DIR / "cm_mobilenetv3_warmstart.png")
    test_clean = {k: v for k, v in tm.items() if k not in ("y_true", "y_pred")}
    best_ck["test_metrics"] = test_clean
    best_ck["training_seconds"] = round(time.time() - t_start, 2)
    torch.save(best_ck, best_path)

    # Merge into classification_experiments.json
    exp_path = REPORTS_DIR / "classification_experiments.json"
    exp = json.loads(exp_path.read_text(encoding="utf-8")) if exp_path.exists() else {}
    exp["mobilenetv3_warmstart_improved"] = {
        "checkpoint": str(best_path),
        "training_seconds": best_ck["training_seconds"],
        "history": history,
        "test_metrics": test_clean,
    }
    exp_path.write_text(json.dumps(exp, indent=2), encoding="utf-8")
    print(f"  [MobileNetV3-WS] Test Acc={test_clean['accuracy']:.4f} | Macro-F1={test_clean['macro_f1']:.4f} | ML-Macro-F1={test_clean['multilabel_macro_f1']:.4f} | CPU={test_clean['avg_cpu_ms']}ms", flush=True)


if __name__ == "__main__":
    main()
