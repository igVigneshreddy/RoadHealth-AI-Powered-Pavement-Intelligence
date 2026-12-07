"""Model factory and public exports for non-YOLO multi-class road segmentation."""

from __future__ import annotations

from typing import Sequence

import torch.nn as nn

from src.models.deeplab import ASPP, DeepLabV3Plus
from src.models.unet import DoubleConv, ResNet34UNet, UNet, init_weights_he


def build_road_segmentation_model(
    arch: str = "unet",
    num_classes: int = 4,
    in_channels: int = 3,
    features: Sequence[int] = (64, 128, 256, 512),
    bilinear: bool = False,
    dropout_rate: float = 0.0,
    pretrained: bool = False,
    backbone: str = "resnet34",
) -> nn.Module:
    """Instantiate a non-YOLO multi-class road segmentation architecture."""
    key = arch.lower().strip()
    if key in ("unet", "u-net"):
        return UNet(
            in_channels=in_channels,
            num_classes=num_classes,
            features=features,
            bilinear=bilinear,
            dropout_rate=dropout_rate,
        )
    if key in ("resnet34_unet", "resnet34-unet"):
        return ResNet34UNet(
            num_classes=num_classes,
            pretrained=pretrained,
            bilinear=bilinear,
            dropout_rate=dropout_rate,
        )
    if key in ("deeplab", "deeplabv3+", "deeplabv3plus"):
        return DeepLabV3Plus(
            num_classes=num_classes,
            backbone=backbone,
            pretrained=pretrained,
            dropout_rate=dropout_rate if dropout_rate > 0.0 else 0.1,
        )
    raise ValueError(f"Unsupported segmentation architecture '{arch}'. Choose 'unet', 'resnet34_unet', or 'deeplabv3plus'.")


__all__ = [
    "ASPP",
    "DeepLabV3Plus",
    "DoubleConv",
    "ResNet34UNet",
    "UNet",
    "build_road_segmentation_model",
    "init_weights_he",
]
