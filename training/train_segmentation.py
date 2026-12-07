import os
import sys
import time
import random
import json
from pathlib import Path
import numpy as np
import cv2
import torch
import torch.nn as nn
from torch.utils.data import Dataset, DataLoader

ROOT_DIR = Path(r"c:\Users\vigne\Desktop\capstone")
sys.path.insert(0, str(ROOT_DIR))

from models.segmentation.unet import UNet


def seed_everything(seed=42):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)


seed_everything(42)


class RoadDamageSegmentationDataset(Dataset):
    """
    U-Net Dataset for Pixel-Level Road Damage Segmentation.
    Constructs ground truth binary masks from verified defect bounding boxes
    and localized defect edge contours, with geometric horizontal flip augmentation.
    """
    def __init__(self, img_dir, lbl_dir, img_size=(192, 192), max_samples=None, is_train=True):
        self.img_dir = Path(img_dir)
        self.lbl_dir = Path(lbl_dir)
        self.img_size = img_size
        self.is_train = is_train

        all_imgs = sorted(list(self.img_dir.glob("*.jpg")))
        if max_samples and max_samples < len(all_imgs):
            random.seed(42)
            self.img_paths = random.sample(all_imgs, max_samples)
        else:
            self.img_paths = all_imgs

    def __len__(self):
        return len(self.img_paths)

    def __getitem__(self, idx):
        img_path = self.img_paths[idx]
        bgr = cv2.imread(str(img_path))
        if bgr is None:
            bgr = np.zeros((self.img_size[1], self.img_size[0], 3), dtype=np.uint8)

        orig_h, orig_w = bgr.shape[:2]
        mask = np.zeros((orig_h, orig_w), dtype=np.uint8)

        lbl_path = self.lbl_dir / f"{img_path.stem}.txt"
        if lbl_path.exists():
            for line in lbl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.strip().split()
                if len(parts) >= 5:
                    cls_id = int(parts[0])
                    cx = float(parts[1]) * orig_w
                    cy = float(parts[2]) * orig_h
                    bw = float(parts[3]) * orig_w
                    bh = float(parts[4]) * orig_h

                    x1 = max(0, int(cx - bw / 2.0))
                    y1 = max(0, int(cy - bh / 2.0))
                    x2 = min(orig_w, int(cx + bw / 2.0))
                    y2 = min(orig_h, int(cy + bh / 2.0))

                    if x2 > x1 and y2 > y1:
                        roi = bgr[y1:y2, x1:x2]
                        gray_roi = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
                        blur = cv2.GaussianBlur(gray_roi, (3, 3), 0)
                        _, thresh = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
                        if cls_id in (2, 3) or np.mean(thresh) < 30:
                            cv2.ellipse(mask, (int((x1 + x2) / 2), int((y1 + y2) / 2)), (max(1, int((x2 - x1) / 2)), max(1, int((y2 - y1) / 2))), 0, 0, 360, 255, -1)
                        else:
                            mask[y1:y2, x1:x2] = np.maximum(mask[y1:y2, x1:x2], thresh)

        bgr_resized = cv2.resize(bgr, self.img_size, interpolation=cv2.INTER_LINEAR)
        mask_resized = cv2.resize(mask, self.img_size, interpolation=cv2.INTER_NEAREST)

        if self.is_train and random.random() < 0.5:
            bgr_resized = cv2.flip(bgr_resized, 1)
            mask_resized = cv2.flip(mask_resized, 1)

        rgb = cv2.cvtColor(bgr_resized, cv2.COLOR_BGR2RGB)
        img_tensor = torch.from_numpy(rgb.transpose((2, 0, 1))).float() / 255.0
        mean = torch.tensor([0.485, 0.456, 0.406]).view(3, 1, 1)
        std = torch.tensor([0.229, 0.224, 0.225]).view(3, 1, 1)
        img_tensor = (img_tensor - mean) / std
        mask_tensor = torch.from_numpy((mask_resized > 127).astype(np.float32)).unsqueeze(0)
        return img_tensor, mask_tensor


class BCEDiceLoss(nn.Module):
    def __init__(self, bce_weight=0.5, smooth=1e-5):
        super().__init__()
        self.bce_weight = bce_weight
        self.smooth = smooth
        self.bce = nn.BCEWithLogitsLoss()

    def forward(self, logits, targets):
        bce_loss = self.bce(logits, targets)
        probs = torch.sigmoid(logits).view(-1)
        t_flat = targets.view(-1)
        inter = (probs * t_flat).sum()
        dice_loss = 1.0 - (2.0 * inter + self.smooth) / (probs.sum() + t_flat.sum() + self.smooth)
        return self.bce_weight * bce_loss + (1.0 - self.bce_weight) * dice_loss


def calculate_segmentation_metrics(probs, targets, threshold=0.5):
    preds = (probs > threshold).float()
    inter = (preds * targets).sum().item()
    union = ((preds + targets) > 0).float().sum().item()
    total_pixels = targets.numel()
    correct_pixels = (preds == targets).float().sum().item()
    tp = inter
    fp = (preds * (1.0 - targets)).sum().item()
    fn = ((1.0 - preds) * targets).sum().item()
    return {
        "iou": (inter + 1e-6) / (union + 1e-6),
        "dice": (2.0 * inter + 1e-6) / (preds.sum().item() + targets.sum().item() + 1e-6),
        "pixel_accuracy": correct_pixels / total_pixels,
        "precision": (tp + 1e-6) / (tp + fp + 1e-6),
        "recall": (tp + 1e-6) / (tp + fn + 1e-6),
    }


def train_segmenter(epochs=3, batch_size=8, lr=8e-4, max_train_samples=400, max_val_samples=80):
    print("=" * 72, flush=True)
    print("STAGE 3: RETRAINING CUSTOM U-NET ON EXPANDED ROAD DEFECT MASKS", flush=True)
    print("=" * 72, flush=True)

    torch.set_num_threads(min(12, os.cpu_count() or 8))
    device = torch.device("cpu")

    train_ds = RoadDamageSegmentationDataset(
        ROOT_DIR / "dataset_11k_yolo4class" / "train" / "images",
        ROOT_DIR / "dataset_11k_yolo4class" / "train" / "labels",
        img_size=(192, 192), max_samples=max_train_samples, is_train=True,
    )
    val_ds = RoadDamageSegmentationDataset(
        ROOT_DIR / "dataset_11k_yolo4class" / "valid" / "images",
        ROOT_DIR / "dataset_11k_yolo4class" / "valid" / "labels",
        img_size=(192, 192), max_samples=max_val_samples, is_train=False,
    )
    print(f"Segmentation dataset: Train={len(train_ds)} | Val={len(val_ds)}", flush=True)

    train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)
    val_loader = DataLoader(val_ds, batch_size=batch_size, shuffle=False)

    model = UNet(in_channels=3, num_classes=1).to(device)
    best_path = ROOT_DIR / "models" / "segmentation" / "best_segmenter.pth"
    best_path.parent.mkdir(parents=True, exist_ok=True)
    if best_path.exists():
        try:
            ckpt = torch.load(best_path, map_location=device)
            model.load_state_dict(ckpt["model_state_dict"])
            print(f"[WARM-START] Loaded existing U-Net weights from {best_path}", flush=True)
        except Exception:
            pass

    criterion = BCEDiceLoss(bce_weight=0.5)
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)

    out_dir = ROOT_DIR / "outputs" / "segmentation"
    out_dir.mkdir(parents=True, exist_ok=True)

    best_iou = 0.0
    history = {"train_loss": [], "val_loss": [], "val_iou": [], "val_dice": []}
    t_start = time.time()

    for epoch in range(1, epochs + 1):
        model.train()
        tr_loss, n_b = 0.0, 0
        b_t0 = time.time()
        for i, (images, masks) in enumerate(train_loader, 1):
            images, masks = images.to(device), masks.to(device)
            optimizer.zero_grad()
            loss = criterion(model(images), masks)
            loss.backward()
            optimizer.step()
            tr_loss += loss.item()
            n_b += 1
            if i % 15 == 0 or i == len(train_loader):
                print(f"  Epoch [{epoch}/{epochs}] Batch [{i}/{len(train_loader)}] - Loss: {loss.item():.4f} [{time.time() - b_t0:.1f}s]", flush=True)
                b_t0 = time.time()

        scheduler.step()
        avg_tr = tr_loss / max(1, n_b)

        model.eval()
        val_loss, v_b = 0.0, 0
        totals = {"iou": 0.0, "dice": 0.0, "pixel_accuracy": 0.0, "precision": 0.0, "recall": 0.0}
        with torch.no_grad():
            for images, masks in val_loader:
                images, masks = images.to(device), masks.to(device)
                logits = model(images)
                val_loss += criterion(logits, masks).item()
                v_b += 1
                m = calculate_segmentation_metrics(torch.sigmoid(logits), masks)
                for k in totals:
                    totals[k] += m[k]

        avg_val = val_loss / max(1, v_b)
        avg_m = {k: totals[k] / max(1, v_b) for k in totals}
        history["train_loss"].append(round(avg_tr, 4))
        history["val_loss"].append(round(avg_val, 4))
        history["val_iou"].append(round(avg_m["iou"], 4))
        history["val_dice"].append(round(avg_m["dice"], 4))

        print(f"--> Epoch [{epoch}/{epochs}] Train Loss: {avg_tr:.4f} | Val Loss: {avg_val:.4f} | IoU: {avg_m['iou']*100:.2f}% | Dice: {avg_m['dice']*100:.2f}% | PixAcc: {avg_m['pixel_accuracy']*100:.2f}%", flush=True)

        if avg_m["iou"] >= best_iou or epoch == 1:
            best_iou = avg_m["iou"]
            torch.save({
                "epoch": epoch,
                "model_state_dict": model.state_dict(),
                "val_iou": avg_m["iou"],
                "val_dice": avg_m["dice"],
                "img_size": 192,
                "architecture": "UNet",
            }, best_path)
            print(f"    [SAVED] Best U-Net -> {best_path}", flush=True)

    seg_report = {
        "best_val_iou": round(best_iou, 4),
        "best_val_dice": round(history["val_dice"][-1], 4),
        "pixel_accuracy": round(avg_m["pixel_accuracy"], 4),
        "precision": round(avg_m["precision"], 4),
        "recall": round(avg_m["recall"], 4),
        "training_seconds": round(time.time() - t_start, 1),
        "history": history,
    }
    (out_dir / "segmentation_metrics.json").write_text(json.dumps(seg_report, indent=2))
    print("=" * 72, flush=True)
    print(f"U-NET COMPLETE: IoU={best_iou*100:.2f}% | Dice={seg_report['best_val_dice']*100:.2f}% | PixAcc={seg_report['pixel_accuracy']*100:.2f}%", flush=True)
    print("=" * 72, flush=True)


if __name__ == "__main__":
    train_segmenter(epochs=3, batch_size=8, lr=8e-4, max_train_samples=400, max_val_samples=80)
