"""
Multi-class segmentation loss functions and overlap evaluation metrics.

Implements:
  - Bounded log-inverse frequency class weighting for severe pixel imbalance (<2% cracks)
  - Multi-class Focal Loss (gamma=2.0, per-class alpha weights)
  - Multi-class Soft Dice Loss (Laplace-smoothed softmax F1)
  - Composite Objective: L = L_Focal + lambda * L_SoftDice
  - Per-class & mean IoU (Jaccard Index), Soft/Hard Dice, Precision, Recall, Pixel Accuracy
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Sequence

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

# Prior class weights: [0=Background, 1=Cracks (<2%), 2=Alligator, 3=Pothole]
DEFAULT_CLASS_WEIGHTS = (0.25, 4.0, 3.0, 3.5)


def compute_class_weights(
    masks: Sequence[np.ndarray] | np.ndarray | torch.Tensor,
    num_classes: int = 4,
    k: float = 1.02,
    min_weight: float = 0.25,
    max_weight: float = 6.0,
) -> torch.Tensor:
    """
    Compute bounded log-inverse class weights: w_c = 1 / ln(k + p_c),
    mean-normalized and clamped to [min_weight, max_weight].
    """
    counts = np.zeros(num_classes, dtype=np.float64)
    if isinstance(masks, torch.Tensor):
        arr = masks.detach().cpu().numpy()
        for c in range(num_classes):
            counts[c] = float((arr == c).sum())
    elif isinstance(masks, np.ndarray):
        for c in range(num_classes):
            counts[c] = float((masks == c).sum())
    else:
        for m in masks:
            arr = np.asarray(m)
            for c in range(num_classes):
                counts[c] += float((arr == c).sum())

    total = max(1.0, float(counts.sum()))
    probs = counts / total
    raw = 1.0 / np.log(k + probs)
    normed = raw / np.mean(raw)
    clamped = np.clip(normed, min_weight, max_weight)
    return torch.tensor(clamped, dtype=torch.float32)


class MultiClassFocalLoss(nn.Module):
    """Multi-class Focal Loss operating on raw logits (B, C, H, W) and integer masks (B, H, W)."""

    def __init__(
        self,
        gamma: float = 2.0,
        alpha: Optional[Sequence[float] | torch.Tensor] = DEFAULT_CLASS_WEIGHTS,
        ignore_index: Optional[int] = None,
    ) -> None:
        super().__init__()
        self.gamma = float(gamma)
        self.ignore_index = ignore_index
        if alpha is not None:
            t = torch.as_tensor(alpha, dtype=torch.float32)
            self.register_buffer("alpha", t)
        else:
            self.alpha = None

    def forward(self, logits: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
        if targets.ndim == 4 and targets.shape[1] == 1:
            targets = targets.squeeze(1)
        targets = targets.long()

        log_probs = F.log_softmax(logits, dim=1)
        probs = torch.exp(log_probs)

        if self.ignore_index is not None:
            valid = targets != self.ignore_index
            safe_targets = torch.where(valid, targets, torch.zeros_like(targets))
        else:
            valid = torch.ones_like(targets, dtype=torch.bool)
            safe_targets = targets

        # Gather p_t and log(p_t) at ground-truth class indices
        pt = probs.gather(1, safe_targets.unsqueeze(1)).squeeze(1).clamp(1e-6, 1.0)
        log_pt = log_probs.gather(1, safe_targets.unsqueeze(1)).squeeze(1)

        focal_factor = (1.0 - pt) ** self.gamma
        loss = -focal_factor * log_pt

        if self.alpha is not None:
            alpha_t = self.alpha.to(logits.device)[safe_targets]
            loss = alpha_t * loss

        if self.ignore_index is not None:
            loss = loss[valid]
            if loss.numel() == 0:
                return logits.sum() * 0.0

        return loss.mean()


class MultiClassSoftDiceLoss(nn.Module):
    """Multi-class Soft Dice Loss using softmax probabilities and Laplace smoothing."""

    def __init__(
        self,
        smooth: float = 1e-5,
        include_background: bool = False,
        class_weights: Optional[Sequence[float] | torch.Tensor] = None,
    ) -> None:
        super().__init__()
        self.smooth = float(smooth)
        self.include_background = include_background
        if class_weights is not None:
            self.register_buffer("class_weights", torch.as_tensor(class_weights, dtype=torch.float32))
        else:
            self.class_weights = None

    def forward(self, logits: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
        if targets.ndim == 4 and targets.shape[1] == 1:
            targets = targets.squeeze(1)
        targets = targets.long()
        num_classes = logits.shape[1]

        probs = F.softmax(logits, dim=1)
        one_hot = F.one_hot(targets.clamp(0, num_classes - 1), num_classes=num_classes)
        one_hot = one_hot.permute(0, 3, 1, 2).float()

        start_c = 0 if self.include_background else 1
        probs_c = probs[:, start_c:]
        one_hot_c = one_hot[:, start_c:]

        dims = (0, 2, 3)
        intersection = (probs_c * one_hot_c).sum(dim=dims)
        cardinality = probs_c.sum(dim=dims) + one_hot_c.sum(dim=dims)
        dice_per_class = (2.0 * intersection + self.smooth) / (cardinality + self.smooth)
        dice_loss_per_class = 1.0 - dice_per_class

        if self.class_weights is not None:
            w = self.class_weights[start_c:].to(logits.device)
            w = w / w.sum().clamp_min(1e-6)
            return (dice_loss_per_class * w).sum()

        return dice_loss_per_class.mean()


class CompositeFocalDiceLoss(nn.Module):
    """
    Composite multi-class segmentation loss:
      L = L_Focal + lambda_dice * L_SoftDice
    """

    def __init__(
        self,
        lambda_dice: float = 1.0,
        gamma: float = 2.0,
        class_weights: Optional[Sequence[float] | torch.Tensor] = DEFAULT_CLASS_WEIGHTS,
        include_background_in_dice: bool = False,
        smooth: float = 1e-5,
    ) -> None:
        super().__init__()
        self.lambda_dice = float(lambda_dice)
        self.focal = MultiClassFocalLoss(gamma=gamma, alpha=class_weights)
        self.dice = MultiClassSoftDiceLoss(
            smooth=smooth,
            include_background=include_background_in_dice,
            class_weights=class_weights,
        )

    def forward(self, logits: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
        return self.focal(logits, targets) + self.lambda_dice * self.dice(logits, targets)


@torch.inference_mode()
def compute_segmentation_metrics(
    logits: torch.Tensor,
    targets: torch.Tensor,
    num_classes: int = 4,
    eps: float = 1e-6,
) -> Dict[str, Any]:
    """
    Compute per-class IoU, mIoU, foreground mIoU, per-class Dice (F1),
    mean foreground Dice, and overall pixel accuracy.
    """
    if targets.ndim == 4 and targets.shape[1] == 1:
        targets = targets.squeeze(1)
    targets = targets.long()
    preds = torch.argmax(logits, dim=1) if logits.ndim == 4 else logits.long()

    per_class_iou: Dict[int, float] = {}
    per_class_dice: Dict[int, float] = {}
    fg_ious: list[float] = []
    fg_dices: list[float] = []

    for c in range(num_classes):
        pred_c = preds == c
        gt_c = targets == c
        tp = float((pred_c & gt_c).sum().item())
        fp = float((pred_c & (~gt_c)).sum().item())
        fn = float(((~pred_c) & gt_c).sum().item())

        denom_iou = tp + fp + fn
        denom_dice = 2.0 * tp + fp + fn

        iou = (tp + eps) / (denom_iou + eps) if denom_iou > 0 else 1.0
        dice = (2.0 * tp + eps) / (denom_dice + eps) if denom_dice > 0 else 1.0
        per_class_iou[c] = round(iou, 4)
        per_class_dice[c] = round(dice, 4)
        if c > 0 and (gt_c.any() or pred_c.any()):
            fg_ious.append(iou)
            fg_dices.append(dice)

    pixel_acc = float((preds == targets).float().mean().item())
    miou = float(np.mean(list(per_class_iou.values())))
    fg_miou = float(np.mean(fg_ious)) if fg_ious else per_class_iou[0]
    fg_dice = float(np.mean(fg_dices)) if fg_dices else per_class_dice[0]

    return {
        "pixel_accuracy": round(pixel_acc, 4),
        "miou": round(miou, 4),
        "fg_miou": round(fg_miou, 4),
        "fg_dice": round(fg_dice, 4),
        "per_class_iou": per_class_iou,
        "per_class_dice": per_class_dice,
    }
