import os
import sys
import time
import json
import random
from pathlib import Path
import numpy as np
from PIL import Image
import torch
import torch.nn as nn
from torch.utils.data import Dataset, DataLoader
from torchvision import transforms
from sklearn.metrics import f1_score, precision_score, recall_score, accuracy_score

ROOT_DIR = Path(r"c:\Users\vigne\Desktop\capstone")
sys.path.insert(0, str(ROOT_DIR))

from models.classification.custom_cnn import CustomRoadDefectCNN, DEFECT_CLASS_NAMES

def seed_everything(seed=42):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)

seed_everything(42)


from concurrent.futures import ThreadPoolExecutor

def _parse_single(args):
    img_path, lbl_path, class_remap = args
    target = [0.0, 0.0, 0.0, 0.0]
    if lbl_path:
        try:
            with open(lbl_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    parts = line.strip().split()
                    if not parts:
                        continue
                    cid = int(parts[0])
                    if class_remap is not None:
                        cid = class_remap.get(cid, -1)
                    if 0 <= cid < 4:
                        target[cid] = 1.0
        except Exception:
            pass
    return (img_path, target)


def index_split(img_dir: Path, lbl_dir: Path, class_remap=None):
    """Fast multi-threaded indexer for (image_path, multi_hot_vector[4]) pairs."""
    if not img_dir.exists() or not lbl_dir.exists():
        return []

    lbl_map = {os.path.splitext(e.name)[0]: e.path for e in os.scandir(lbl_dir) if e.name.endswith(".txt")}
    tasks = []
    for e in os.scandir(img_dir):
        low = e.name.lower()
        if low.endswith((".jpg", ".jpeg", ".png")):
            stem = os.path.splitext(e.name)[0]
            tasks.append((e.path, lbl_map.get(stem), class_remap))

    with ThreadPoolExecutor(max_workers=8) as ex:
        records = list(ex.map(_parse_single, tasks))
    return records


class MultiLabelRoadDataset(Dataset):
    def __init__(self, records, transform=None):
        self.records = records
        self.transform = transform

    def __len__(self):
        return len(self.records)

    def __getitem__(self, idx):
        path, target = self.records[idx]
        try:
            img = Image.open(path).convert("RGB")
        except Exception:
            img = Image.new("RGB", (128, 128), (128, 128, 128))
        if self.transform:
            img = self.transform(img)
        return img, torch.tensor(target, dtype=torch.float32)


def train_defect_cnn_10k(epochs=3, batch_size=64, lr=2e-3, img_size=96):
    print("=" * 72, flush=True)
    print("TRAINING CUSTOM ROAD DEFECT CNN ON 10,000+ LABELED ROAD IMAGES", flush=True)
    print("=" * 72, flush=True)

    torch.set_num_threads(min(12, os.cpu_count() or 8))
    device = torch.device("cpu")

    # 1. Load cached manifest or index all 10,000+ labeled images across project datasets
    manifest_path = ROOT_DIR / "dataset" / "defect_10k_manifest.json"
    t_idx = time.time()
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        train_records = manifest["train"]
        val_records = manifest["val"]
        test_records = manifest["test"]
        print(f"Loaded cached manifest in {time.time() - t_idx:.2f}s.", flush=True)
    else:
        train_records = []
        train_records.extend(index_split(
            ROOT_DIR / "dataset_11k_yolo4class" / "train" / "images",
            ROOT_DIR / "dataset_11k_yolo4class" / "train" / "labels",
        ))
        train_records.extend(index_split(
            ROOT_DIR / "rdd_yolo_dataset" / "images" / "train",
            ROOT_DIR / "rdd_yolo_dataset" / "labels" / "train",
        ))
        train_records.extend(index_split(
            ROOT_DIR / "training_data" / "images" / "train",
            ROOT_DIR / "training_data" / "labels" / "train",
            class_remap={0: 3},
        ))
        val_records = index_split(
            ROOT_DIR / "dataset_11k_yolo4class" / "valid" / "images",
            ROOT_DIR / "dataset_11k_yolo4class" / "valid" / "labels",
        )
        test_records = index_split(
            ROOT_DIR / "dataset_11k_yolo4class" / "test" / "images",
            ROOT_DIR / "dataset_11k_yolo4class" / "test" / "labels",
        )
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps({"train": train_records, "val": val_records, "test": test_records}), encoding="utf-8")

    total_images = len(train_records) + len(val_records) + len(test_records)
    print(f"Indexed {total_images:,} labeled road images in {time.time() - t_idx:.1f}s:", flush=True)
    print(f"  Train: {len(train_records):,} | Val: {len(val_records):,} | Test: {len(test_records):,}", flush=True)

    # Compute class counts and pos_weight for imbalanced classes
    y_train_np = np.array([r[1] for r in train_records], dtype=np.float32)
    pos_counts = y_train_np.sum(axis=0)
    neg_counts = len(train_records) - pos_counts
    pos_weight = np.clip(neg_counts / np.maximum(pos_counts, 1.0), 1.0, 5.0)
    for i, name in enumerate(DEFECT_CLASS_NAMES):
        print(f"  Class {i} ({name:<20}): {int(pos_counts[i]):>5} positives (pos_weight={pos_weight[i]:.2f})", flush=True)

    train_tf = transforms.Compose([
        transforms.Resize((img_size, img_size)),
        transforms.RandomHorizontalFlip(p=0.5),
        transforms.ColorJitter(brightness=0.2, contrast=0.2, saturation=0.1),
        transforms.ToTensor(),
        transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
    ])
    eval_tf = transforms.Compose([
        transforms.Resize((img_size, img_size)),
        transforms.ToTensor(),
        transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
    ])

    train_loader = DataLoader(MultiLabelRoadDataset(train_records, train_tf), batch_size=batch_size, shuffle=True, num_workers=0)
    val_loader = DataLoader(MultiLabelRoadDataset(val_records, eval_tf), batch_size=batch_size, shuffle=False, num_workers=0)
    test_loader = DataLoader(MultiLabelRoadDataset(test_records, eval_tf), batch_size=batch_size, shuffle=False, num_workers=0)

    model = CustomRoadDefectCNN(num_classes=4).to(device)
    criterion = nn.BCEWithLogitsLoss(pos_weight=torch.tensor(pos_weight, dtype=torch.float32, device=device))
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)

    best_path = ROOT_DIR / "models" / "classification" / "best_defect_cnn_10k.pth"
    best_path.parent.mkdir(parents=True, exist_ok=True)
    out_dir = ROOT_DIR / "outputs" / "classification"
    out_dir.mkdir(parents=True, exist_ok=True)

    best_val_f1 = 0.0
    history = {"train_loss": [], "val_loss": [], "val_macro_f1": [], "val_micro_f1": []}

    t_start = time.time()
    for epoch in range(1, epochs + 1):
        model.train()
        tr_loss = 0.0
        n_tr = 0
        ep_t0 = time.time()

        for b_idx, (imgs, targets) in enumerate(train_loader, 1):
            imgs, targets = imgs.to(device), targets.to(device)
            optimizer.zero_grad()
            logits = model(imgs)
            loss = criterion(logits, targets)
            loss.backward()
            optimizer.step()

            tr_loss += loss.item() * imgs.size(0)
            n_tr += imgs.size(0)

            if b_idx % 25 == 0 or b_idx == len(train_loader):
                print(f"  Epoch [{epoch}/{epochs}] Batch [{b_idx}/{len(train_loader)}] - Loss: {loss.item():.4f} ({time.time() - ep_t0:.1f}s)", flush=True)

        scheduler.step()
        avg_tr_loss = tr_loss / max(1, n_tr)

        # Validation
        model.eval()
        val_loss = 0.0
        n_val = 0
        all_probs, all_true = [], []
        with torch.no_grad():
            for imgs, targets in val_loader:
                imgs, targets = imgs.to(device), targets.to(device)
                logits = model(imgs)
                loss = criterion(logits, targets)
                val_loss += loss.item() * imgs.size(0)
                n_val += imgs.size(0)
                all_probs.append(torch.sigmoid(logits).cpu().numpy())
                all_true.append(targets.cpu().numpy())

        avg_val_loss = val_loss / max(1, n_val)
        y_prob = np.vstack(all_probs)
        y_true = np.vstack(all_true)
        y_pred = (y_prob >= 0.5).astype(np.float32)

        macro_f1 = float(f1_score(y_true, y_pred, average="macro", zero_division=0))
        micro_f1 = float(f1_score(y_true, y_pred, average="micro", zero_division=0))

        history["train_loss"].append(round(avg_tr_loss, 4))
        history["val_loss"].append(round(avg_val_loss, 4))
        history["val_macro_f1"].append(round(macro_f1, 4))
        history["val_micro_f1"].append(round(micro_f1, 4))

        print(f"--> Epoch [{epoch}/{epochs}] Train Loss: {avg_tr_loss:.4f} | Val Loss: {avg_val_loss:.4f} | Val Macro-F1: {macro_f1*100:.2f}% | Val Micro-F1: {micro_f1*100:.2f}% [{time.time() - ep_t0:.1f}s]", flush=True)

        if macro_f1 >= best_val_f1 or epoch == 1:
            best_val_f1 = macro_f1
            torch.save({
                "epoch": epoch,
                "model_state_dict": model.state_dict(),
                "img_size": img_size,
                "classes": DEFECT_CLASS_NAMES,
                "val_macro_f1": macro_f1,
                "val_micro_f1": micro_f1,
                "train_images": len(train_records),
                "total_dataset_images": total_images,
                "architecture": "CustomRoadDefectCNN",
            }, best_path)
            print(f"    [SAVED] Best 10k Defect CNN -> {best_path}", flush=True)

    # Final evaluation on held-out test set
    ckpt = torch.load(best_path, map_location=device)
    model.load_state_dict(ckpt["model_state_dict"])
    model.eval()

    test_probs, test_true = [], []
    with torch.no_grad():
        for imgs, targets in test_loader:
            logits = model(imgs.to(device))
            test_probs.append(torch.sigmoid(logits).cpu().numpy())
            test_true.append(targets.numpy())

    y_prob = np.vstack(test_probs)
    y_true = np.vstack(test_true)

    # Find optimal per-class thresholds on val set? Use 0.50 standard + report per-class metrics
    y_pred = (y_prob >= 0.5).astype(np.float32)

    macro_f1 = float(f1_score(y_true, y_pred, average="macro", zero_division=0))
    micro_f1 = float(f1_score(y_true, y_pred, average="micro", zero_division=0))
    macro_prec = float(precision_score(y_true, y_pred, average="macro", zero_division=0))
    macro_rec = float(recall_score(y_true, y_pred, average="macro", zero_division=0))
    per_class = {}
    for i, name in enumerate(DEFECT_CLASS_NAMES):
        per_class[name] = {
            "accuracy": round(float(accuracy_score(y_true[:, i], y_pred[:, i])), 4),
            "precision": round(float(precision_score(y_true[:, i], y_pred[:, i], zero_division=0)), 4),
            "recall": round(float(recall_score(y_true[:, i], y_pred[:, i], zero_division=0)), 4),
            "f1": round(float(f1_score(y_true[:, i], y_pred[:, i], zero_division=0)), 4),
        }

    report = {
        "architecture": "CustomRoadDefectCNN",
        "total_dataset_images": total_images,
        "train_images": len(train_records),
        "val_images": len(val_records),
        "test_images": len(test_records),
        "img_size": img_size,
        "epochs": epochs,
        "training_seconds": round(time.time() - t_start, 1),
        "test_macro_f1": round(macro_f1, 4),
        "test_micro_f1": round(micro_f1, 4),
        "test_macro_precision": round(macro_prec, 4),
        "test_macro_recall": round(macro_rec, 4),
        "per_class_metrics": per_class,
        "history": history,
    }
    (out_dir / "defect_cnn_10k_metrics.json").write_text(json.dumps(report, indent=2))

    print("\n" + "=" * 72, flush=True)
    print(f"10K CUSTOM DEFECT CNN TEST RESULTS ({len(test_records)} test images):", flush=True)
    print(f"  Macro F1  : {macro_f1*100:.2f}% | Micro F1: {micro_f1*100:.2f}%", flush=True)
    print(f"  Precision : {macro_prec*100:.2f}% | Recall  : {macro_rec*100:.2f}%", flush=True)
    for name, m in per_class.items():
        print(f"  - {name:<20}: Acc={m['accuracy']*100:.1f}%, P={m['precision']*100:.1f}%, R={m['recall']*100:.1f}%, F1={m['f1']*100:.1f}%", flush=True)
    print("=" * 72, flush=True)


if __name__ == "__main__":
    train_defect_cnn_10k(epochs=3, batch_size=64, lr=2e-3, img_size=96)
