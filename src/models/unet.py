"""
Modular U-Net architectures for non-YOLO multi-class road distress segmentation.

Synthesizes concepts from:
  - Contracting/expansive path with DoubleConv & skip-connection concatenation (IHq1t7NxS8k)
  - Clean PyTorch modular blocks & shape-safe upsampling (HS3Q_90hnDg)
  - He/Kaiming normal initialization for stable gradient flow (oxcgx75k6yU)
"""

from __future__ import annotations

from typing import Dict, Sequence, Tuple

import torch
import torch.nn as nn
import torch.nn.functional as F
from torchvision.models import ResNet34_Weights, resnet34


def init_weights_he(module: nn.Module) -> None:
    """Apply He/Kaiming normal initialization to Conv2d and ConvTranspose2d layers."""
    for m in module.modules():
        if isinstance(m, (nn.Conv2d, nn.ConvTranspose2d)):
            nn.init.kaiming_normal_(m.weight, mode="fan_out", nonlinearity="relu")
            if m.bias is not None:
                nn.init.zeros_(m.bias)
        elif isinstance(m, nn.BatchNorm2d):
            nn.init.ones_(m.weight)
            nn.init.zeros_(m.bias)


def _match_spatial(x: torch.Tensor, target: torch.Tensor) -> torch.Tensor:
    """Pad or crop tensor `x` spatially to match `target` (H, W)."""
    diff_y = target.size(2) - x.size(2)
    diff_x = target.size(3) - x.size(3)
    if diff_y == 0 and diff_x == 0:
        return x
    if diff_y >= 0 and diff_x >= 0:
        return F.pad(x, [diff_x // 2, diff_x - diff_x // 2, diff_y // 2, diff_y - diff_y // 2])
    return F.interpolate(x, size=target.shape[-2:], mode="bilinear", align_corners=False)


class DoubleConv(nn.Module):
    """Two consecutive (Conv2d 3x3 -> BatchNorm2d -> ReLU) blocks with optional Dropout2d."""

    def __init__(self, in_channels: int, out_channels: int, dropout_rate: float = 0.0) -> None:
        super().__init__()
        layers: list[nn.Module] = [
            nn.Conv2d(in_channels, out_channels, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm2d(out_channels),
            nn.ReLU(inplace=True),
        ]
        if dropout_rate > 0.0:
            layers.append(nn.Dropout2d(p=dropout_rate))
        layers.extend(
            [
                nn.Conv2d(out_channels, out_channels, kernel_size=3, padding=1, bias=False),
                nn.BatchNorm2d(out_channels),
                nn.ReLU(inplace=True),
            ]
        )
        self.conv = nn.Sequential(*layers)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.conv(x)


class UNet(nn.Module):
    """
    Modular multi-class U-Net supporting arbitrary channel depths, dropout rates,
    and either transposed convolutions or bilinear upsampling.

    Classes (default num_classes=4):
      0: Background / Healthy Pavement
      1: Longitudinal & Transverse Cracks
      2: Alligator / Fatigue Cracking
      3: Potholes / Localized Surface Loss
    """

    def __init__(
        self,
        in_channels: int = 3,
        num_classes: int = 4,
        features: Sequence[int] = (64, 128, 256, 512),
        bilinear: bool = False,
        dropout_rate: float = 0.0,
        init_he: bool = True,
    ) -> None:
        super().__init__()
        if len(features) < 2:
            raise ValueError("`features` must contain at least 2 channel stages.")
        if not 0.0 <= dropout_rate < 1.0:
            raise ValueError("`dropout_rate` must be in [0.0, 1.0).")

        self.in_channels = in_channels
        self.num_classes = num_classes
        self.features = tuple(int(f) for f in features)
        self.bilinear = bilinear
        self.dropout_rate = float(dropout_rate)

        self.downs = nn.ModuleList()
        self.ups = nn.ModuleList()
        self.pool = nn.MaxPool2d(kernel_size=2, stride=2)

        ch = in_channels
        for idx, feat in enumerate(self.features):
            # Apply mild dropout in deeper encoder stages if configured
            stage_drop = self.dropout_rate * 0.5 if idx >= len(self.features) // 2 else 0.0
            self.downs.append(DoubleConv(ch, feat, dropout_rate=stage_drop))
            ch = feat

        self.bottleneck = DoubleConv(self.features[-1], self.features[-1] * 2, dropout_rate=self.dropout_rate)

        for feat in reversed(self.features):
            if self.bilinear:
                up_layer: nn.Module = nn.Sequential(
                    nn.Upsample(scale_factor=2, mode="bilinear", align_corners=False),
                    nn.Conv2d(feat * 2, feat, kernel_size=1, bias=False),
                )
            else:
                up_layer = nn.ConvTranspose2d(feat * 2, feat, kernel_size=2, stride=2)
            self.ups.append(up_layer)
            self.ups.append(DoubleConv(feat * 2, feat, dropout_rate=self.dropout_rate * 0.5))

        self.final_conv = nn.Conv2d(self.features[0], num_classes, kernel_size=1)

        if init_he:
            init_weights_he(self)

    def forward_with_features(self, x: torch.Tensor) -> Tuple[torch.Tensor, Dict[str, object]]:
        """Run forward pass and return logits alongside intermediate encoder/bottleneck/decoder shapes."""
        skips: list[torch.Tensor] = []
        encoder_shapes: list[Tuple[int, ...]] = []
        decoder_shapes: list[Tuple[int, ...]] = []

        curr = x
        for down in self.downs:
            curr = down(curr)
            skips.append(curr)
            encoder_shapes.append(tuple(curr.shape))
            curr = self.pool(curr)

        curr = self.bottleneck(curr)
        bottleneck_shape = tuple(curr.shape)

        skips = skips[::-1]
        for idx in range(0, len(self.ups), 2):
            curr = self.ups[idx](curr)
            skip = skips[idx // 2]
            curr = _match_spatial(curr, skip)
            curr = torch.cat((skip, curr), dim=1)
            curr = self.ups[idx + 1](curr)
            decoder_shapes.append(tuple(curr.shape))

        logits = self.final_conv(curr)
        return logits, {
            "encoder_shapes": encoder_shapes,
            "bottleneck_shape": bottleneck_shape,
            "decoder_shapes": decoder_shapes,
        }

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        logits, _ = self.forward_with_features(x)
        return logits


class _ResNetDecoderStage(nn.Module):
    """Decoder stage fusing upsampled features with a ResNet encoder skip connection."""

    def __init__(
        self,
        in_channels: int,
        skip_channels: int,
        out_channels: int,
        bilinear: bool = True,
        dropout_rate: float = 0.0,
    ) -> None:
        super().__init__()
        if bilinear:
            self.up: nn.Module = nn.Upsample(scale_factor=2, mode="bilinear", align_corners=False)
        else:
            self.up = nn.ConvTranspose2d(in_channels, in_channels, kernel_size=2, stride=2)
        self.block = DoubleConv(in_channels + skip_channels, out_channels, dropout_rate=dropout_rate)

    def forward(self, x: torch.Tensor, skip: torch.Tensor) -> torch.Tensor:
        x = self.up(x)
        x = _match_spatial(x, skip)
        return self.block(torch.cat([skip, x], dim=1))


class ResNet34UNet(nn.Module):
    """
    Multi-class U-Net with a ResNet-34 encoder backbone and skip connections.

    Uses Torchvision ResNet-34 feature stages (64, 64, 128, 256, 512) without YOLO.
    """

    def __init__(
        self,
        num_classes: int = 4,
        pretrained: bool = False,
        bilinear: bool = True,
        dropout_rate: float = 0.0,
    ) -> None:
        super().__init__()
        self.num_classes = num_classes
        self.bilinear = bilinear
        self.dropout_rate = float(dropout_rate)

        weights = ResNet34_Weights.DEFAULT if pretrained else None
        encoder = resnet34(weights=weights)

        self.stem = nn.Sequential(encoder.conv1, encoder.bn1, encoder.relu)  # /2, 64
        self.maxpool = encoder.maxpool  # /4, 64
        self.layer1 = encoder.layer1  # /4, 64
        self.layer2 = encoder.layer2  # /8, 128
        self.layer3 = encoder.layer3  # /16, 256
        self.layer4 = encoder.layer4  # /32, 512

        self.dec4 = _ResNetDecoderStage(512, 256, 256, bilinear=bilinear, dropout_rate=dropout_rate)
        self.dec3 = _ResNetDecoderStage(256, 128, 128, bilinear=bilinear, dropout_rate=dropout_rate * 0.5)
        self.dec2 = _ResNetDecoderStage(128, 64, 64, bilinear=bilinear, dropout_rate=0.0)
        self.dec1 = _ResNetDecoderStage(64, 64, 32, bilinear=bilinear, dropout_rate=0.0)

        self.head = nn.Sequential(
            nn.Conv2d(32, 32, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm2d(32),
            nn.ReLU(inplace=True),
            nn.Conv2d(32, num_classes, kernel_size=1),
        )

    def forward_with_features(self, x: torch.Tensor) -> Tuple[torch.Tensor, Dict[str, object]]:
        h, w = x.shape[-2:]
        s0 = self.stem(x)
        s1 = self.layer1(self.maxpool(s0))
        s2 = self.layer2(s1)
        s3 = self.layer3(s2)
        s4 = self.layer4(s3)

        d4 = self.dec4(s4, s3)
        d3 = self.dec3(d4, s2)
        d2 = self.dec2(d3, s1)
        d1 = self.dec1(d2, s0)

        up = F.interpolate(d1, size=(h, w), mode="bilinear", align_corners=False)
        logits = self.head(up)
        return logits, {
            "encoder_shapes": [tuple(s0.shape), tuple(s1.shape), tuple(s2.shape), tuple(s3.shape)],
            "bottleneck_shape": tuple(s4.shape),
            "decoder_shapes": [tuple(d4.shape), tuple(d3.shape), tuple(d2.shape), tuple(d1.shape)],
        }

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        logits, _ = self.forward_with_features(x)
        return logits
