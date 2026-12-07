"""
Reusable PyTorch training and validation routines for multi-class road segmentation.

Follows the structured training/validation loop workflow from HS3Q_90hnDg & oxcgx75k6yU.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import torch
import torch.nn as nn
from torch.utils.data import DataLoader

from src.metrics.losses import CompositeFocalDiceLoss, compute_segmentation_metrics


def train_step(
    model: nn.Module,
    images: torch.Tensor,
    masks: torch.Tensor,
    criterion: nn.Module,
    optimizer: torch.optim.Optimizer,
    device: torch.device | str = "cpu",
) -> float:
    """Execute one forward + backward + optimizer step and return scalar loss."""
    model.train()
    images = images.to(device)
    masks = masks.to(device)
    optimizer.zero_grad(set_to_none=True)
    logits = model(images)
    loss = criterion(logits, masks)
    loss.backward()
    torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=5.0)
    optimizer.step()
    return float(loss.item())


@torch.inference_mode()
def evaluate_epoch(
    model: nn.Module,
    loader: DataLoader,
    criterion: Optional[nn.Module] = None,
    device: torch.device | str = "cpu",
    num_classes: int = 4,
) -> Dict[str, Any]:
    """Evaluate model across a validation loader and aggregate IoU/Dice metrics."""
    model.eval()
    total_loss = 0.0
    n_batches = 0
    all_logits = []
    all_targets = []

    for images, masks in loader:
        images = images.to(device)
        masks = masks.to(device)
        logits = model(images)
        if criterion is not None:
            total_loss += float(criterion(logits, masks).item())
        n_batches += 1
        all_logits.append(logits.cpu())
        all_targets.append(masks.cpu())

    if n_batches == 0:
        return {"loss": 0.0, "miou": 0.0, "fg_miou": 0.0, "fg_dice": 0.0, "pixel_accuracy": 0.0}

    metrics = compute_segmentation_metrics(
        torch.cat(all_logits, dim=0),
        torch.cat(all_targets, dim=0),
        num_classes=num_classes,
    )
    metrics["loss"] = round(total_loss / max(1, n_batches), 4)
    return metrics


def train_segmentation_model(
    model: nn.Module,
    train_loader: DataLoader,
    val_loader: Optional[DataLoader] = None,
    epochs: int = 5,
    lr: float = 3e-4,
    lambda_dice: float = 1.0,
    device: torch.device | str = "cpu",
    checkpoint_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Train a segmentation model using AdamW + CosineAnnealingLR + CompositeFocalDiceLoss."""
    dev = torch.device(device)
    model = model.to(dev)
    criterion = CompositeFocalDiceLoss(lambda_dice=lambda_dice).to(dev)
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=max(1, epochs))

    history = []
    best_score = -1.0

    for epoch in range(1, epochs + 1):
        running_loss = 0.0
        steps = 0
        for images, masks in train_loader:
            running_loss += train_step(model, images, masks, criterion, optimizer, device=dev)
            steps += 1
        scheduler.step()

        train_loss = round(running_loss / max(1, steps), 4)
        record: Dict[str, Any] = {"epoch": epoch, "train_loss": train_loss}

        if val_loader is not None:
            val_metrics = evaluate_epoch(model, val_loader, criterion=criterion, device=dev)
            record["val"] = val_metrics
            score = float(val_metrics["fg_miou"])
        else:
            score = -train_loss

        if checkpoint_path is not None and score > best_score:
            best_score = score
            torch.save(
                {
                    "epoch": epoch,
                    "model_state_dict": model.state_dict(),
                    "best_score": best_score,
                },
                checkpoint_path,
            )

        history.append(record)

    return {"history": history, "best_score": best_score}
