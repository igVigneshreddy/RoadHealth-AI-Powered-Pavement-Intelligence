"""
PyTorch Dataset & Albumentations Preprocessing Pipeline for Multi-Class Road Distress Segmentation.

Synthesizes dataset loader patterns from HS3Q_90hnDg with illumination-resilient
road augmentations (CLAHE, RandomBrightnessContrast, MotionBlur, Perspective, Flip).

Target Classes:
  0: Background / Healthy Pavement
  1: Longitudinal & Transverse Cracks
  2: Alligator / Fatigue Cracking
  3: Potholes / Localized Surface Loss
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import albumentations as A
import cv2
import numpy as np
import torch
from torch.utils.data import DataLoader, Dataset

CLASS_NAMES: Dict[int, str] = {
    0: "Background / Healthy Pavement",
    1: "Longitudinal & Transverse Cracks",
    2: "Alligator / Fatigue Cracking",
    3: "Potholes / Localized Surface Loss",
}

IMAGENET_MEAN = (0.485, 0.456, 0.406)
IMAGENET_STD = (0.229, 0.224, 0.225)


def build_road_transforms(
    img_size: int = 256,
    is_train: bool = True,
    apply_clahe_eval: bool = False,
) -> A.Compose:
    """
    Build Albumentations pipeline resilient to outdoor road illumination shifts,
    motion blur from dashcams, and camera perspective distortions.
    """
    if is_train:
        transforms = [
            A.Resize(img_size, img_size, interpolation=cv2.INTER_LINEAR, mask_interpolation=cv2.INTER_NEAREST),
            A.CLAHE(clip_limit=2.0, tile_grid_size=(8, 8), p=0.5),
            A.RandomBrightnessContrast(brightness_limit=0.25, contrast_limit=0.25, p=0.5),
            A.MotionBlur(blur_limit=(3, 7), p=0.3),
            A.Perspective(scale=(0.03, 0.08), p=0.4),
            A.HorizontalFlip(p=0.5),
            A.Normalize(mean=IMAGENET_MEAN, std=IMAGENET_STD),
        ]
    else:
        transforms = [
            A.Resize(img_size, img_size, interpolation=cv2.INTER_LINEAR, mask_interpolation=cv2.INTER_NEAREST),
        ]
        if apply_clahe_eval:
            transforms.append(A.CLAHE(clip_limit=2.0, tile_grid_size=(8, 8), p=1.0))
        transforms.append(A.Normalize(mean=IMAGENET_MEAN, std=IMAGENET_STD))

    return A.Compose(transforms)


def synthesize_multiclass_mask_from_boxes(
    bgr: np.ndarray,
    boxes: Sequence[Sequence[float]],
    labels: Sequence[int],
) -> np.ndarray:
    """
    Convert repo box annotations into a 4-class pixel mask {0, 1, 2, 3}:
      - RDD labels 1 (Longitudinal) & 2 (Transverse) -> Class 1 (Cracks)
      - RDD label  3 (Alligator)                    -> Class 2 (Alligator)
      - RDD label  4 (Pothole)                      -> Class 3 (Pothole)
    """
    h, w = bgr.shape[:2]
    mask = np.zeros((h, w), dtype=np.uint8)
    if not boxes:
        return mask

    lab_l = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)[:, :, 0]
    clahe_l = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(lab_l)

    for box, cid in zip(boxes, labels):
        x1, y1, x2, y2 = [int(round(v)) for v in box]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        bw, bh = x2 - x1, y2 - y1
        if bw < 4 or bh < 4:
            continue

        roi_l = clahe_l[y1:y2, x1:x2]
        blur = cv2.GaussianBlur(roi_l, (3, 3), 0)
        _, otsu = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

        if int(cid) == 4:  # Pothole -> Class 3
            ell = np.zeros((bh, bw), dtype=np.uint8)
            cv2.ellipse(
                ell,
                (bw // 2, bh // 2),
                (max(1, int(bw * 0.44)), max(1, int(bh * 0.44))),
                0,
                0,
                360,
                255,
                -1,
            )
            combined = cv2.bitwise_and(otsu, ell)
            if combined.mean() < 25:
                combined = ell
            roi_out = mask[y1:y2, x1:x2]
            roi_out[combined > 127] = 3
        else:
            target_cls = 2 if int(cid) == 3 else 1
            k = max(5, (min(bw, bh) // 8) | 1)
            kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
            bh_img = cv2.morphologyEx(roi_l, cv2.MORPH_BLACKHAT, kernel)
            bh_thresh = (bh_img > max(18, int(np.percentile(bh_img, 78)))).astype(np.uint8) * 255
            crack_m = cv2.bitwise_or(bh_thresh, cv2.bitwise_and(otsu, (bh_img > 10).astype(np.uint8) * 255))
            if crack_m.mean() < 8:
                crack_m = otsu
            roi_out = mask[y1:y2, x1:x2]
            # Higher-severity class (e.g. pothole=3) is not overwritten by lower-severity cracks
            update = (crack_m > 127) & (roi_out < target_cls)
            roi_out[update] = target_cls

    return mask


class RoadDefectDataset(Dataset):
    """
    PyTorch Dataset for multi-class road defect segmentation.

    Supports three initialization modes:
      1. `image_paths` and `mask_paths` (paired files: .png/.jpg/.npy masks with IDs {0,1,2,3})
      2. `records` (list of dicts from `datasets/prepared/segmentation_splits.json`)
      3. `samples` (in-memory sequence of `(rgb_uint8_image, uint8_mask)` tuples for testing)
    """

    def __init__(
        self,
        image_paths: Optional[Sequence[str | Path]] = None,
        mask_paths: Optional[Sequence[str | Path]] = None,
        records: Optional[Sequence[Dict[str, Any]]] = None,
        samples: Optional[Sequence[Tuple[np.ndarray, np.ndarray]]] = None,
        img_size: int = 256,
        is_train: bool = True,
        transform: Optional[A.Compose] = None,
        num_classes: int = 4,
    ) -> None:
        self.img_size = int(img_size)
        self.is_train = bool(is_train)
        self.num_classes = int(num_classes)
        self.transform = transform if transform is not None else build_road_transforms(img_size=img_size, is_train=is_train)

        self.mode: str
        self.image_paths: List[Path] = []
        self.mask_paths: List[Path] = []
        self.records: List[Dict[str, Any]] = []
        self.samples: List[Tuple[np.ndarray, np.ndarray]] = []

        if samples is not None:
            self.mode = "memory"
            self.samples = list(samples)
        elif records is not None:
            self.mode = "records"
            self.records = list(records)
        elif image_paths is not None and mask_paths is not None:
            if len(image_paths) != len(mask_paths):
                raise ValueError("`image_paths` and `mask_paths` must have the same length.")
            self.mode = "files"
            self.image_paths = [Path(p) for p in image_paths]
            self.mask_paths = [Path(p) for p in mask_paths]
        else:
            raise ValueError("Provide either (`image_paths` + `mask_paths`), `records`, or `samples`.")

    @classmethod
    def from_splits_json(
        cls,
        json_path: str | Path,
        split: str = "train",
        img_size: int = 256,
        is_train: Optional[bool] = None,
        max_samples: Optional[int] = None,
    ) -> "RoadDefectDataset":
        """Load dataset directly from `datasets/prepared/segmentation_splits.json`."""
        data = json.loads(Path(json_path).read_text(encoding="utf-8"))
        splits = data.get("splits", data)
        if split not in splits:
            raise KeyError(f"Split '{split}' not found in {json_path}. Available: {list(splits.keys())}")
        recs = list(splits[split])
        if max_samples is not None:
            recs = recs[: int(max_samples)]
        train_flag = (split == "train") if is_train is None else bool(is_train)
        return cls(records=recs, img_size=img_size, is_train=train_flag)

    def __len__(self) -> int:
        if self.mode == "memory":
            return len(self.samples)
        if self.mode == "records":
            return len(self.records)
        return len(self.image_paths)

    def _load_pair(self, idx: int) -> Tuple[np.ndarray, np.ndarray]:
        if self.mode == "memory":
            img, msk = self.samples[idx]
            return np.asarray(img, dtype=np.uint8), np.asarray(msk, dtype=np.uint8)

        if self.mode == "records":
            rec = self.records[idx]
            bgr = cv2.imread(str(rec["path"]))
            if bgr is None:
                bgr = np.zeros((self.img_size, self.img_size, 3), dtype=np.uint8)
                mask = np.zeros((self.img_size, self.img_size), dtype=np.uint8)
            else:
                mask = synthesize_multiclass_mask_from_boxes(bgr, rec.get("boxes", []), rec.get("labels", []))
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            return rgb, mask

        img_path = self.image_paths[idx]
        msk_path = self.mask_paths[idx]
        bgr = cv2.imread(str(img_path))
        if bgr is None:
            raise FileNotFoundError(f"Could not read image: {img_path}")
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)

        if msk_path.suffix.lower() == ".npy":
            mask = np.load(str(msk_path)).astype(np.uint8)
        else:
            mask = cv2.imread(str(msk_path), cv2.IMREAD_GRAYSCALE)
            if mask is None:
                raise FileNotFoundError(f"Could not read mask: {msk_path}")
        return rgb, mask

    def __getitem__(self, idx: int) -> Tuple[torch.Tensor, torch.Tensor]:
        rgb, mask = self._load_pair(idx)
        augmented = self.transform(image=rgb, mask=mask)
        img_np = augmented["image"]  # float32 (H, W, 3) normalized
        msk_np = np.clip(augmented["mask"], 0, self.num_classes - 1).astype(np.int64)

        img_tensor = torch.from_numpy(np.ascontiguousarray(img_np.transpose(2, 0, 1))).float()
        msk_tensor = torch.from_numpy(np.ascontiguousarray(msk_np)).long()
        return img_tensor, msk_tensor


def create_road_dataloaders(
    train_dataset: Dataset,
    val_dataset: Optional[Dataset] = None,
    batch_size: int = 8,
    num_workers: int = 0,
) -> Tuple[DataLoader, Optional[DataLoader]]:
    """Create PyTorch DataLoaders for training and optional validation."""
    train_loader = DataLoader(
        train_dataset,
        batch_size=batch_size,
        shuffle=True,
        num_workers=num_workers,
        pin_memory=torch.cuda.is_available(),
    )
    val_loader = None
    if val_dataset is not None:
        val_loader = DataLoader(
            val_dataset,
            batch_size=batch_size,
            shuffle=False,
            num_workers=num_workers,
            pin_memory=torch.cuda.is_available(),
        )
    return train_loader, val_loader
