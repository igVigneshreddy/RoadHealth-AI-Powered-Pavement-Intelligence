"""
DeepLabV3+ with Atrous Spatial Pyramid Pooling (ASPP) for multi-class road distress segmentation.

Designed to capture both thin hairline cracks (via high-resolution stride-4 low-level skip
features and small receptive-field branches) and broad pothole cavities (via multi-rate dilated
atrous convolutions + global image pooling). Strictly Zero YOLO.
"""

from __future__ import annotations

from typing import Dict, Sequence, Tuple

import torch
import torch.nn as nn
import torch.nn.functional as F
from torchvision.models import ResNet34_Weights, ResNet50_Weights, resnet34, resnet50

from src.models.unet import init_weights_he


class ASPPConv(nn.Sequential):
    def __init__(self, in_channels: int, out_channels: int, dilation: int) -> None:
        super().__init__(
            nn.Conv2d(
                in_channels,
                out_channels,
                kernel_size=3,
                padding=dilation,
                dilation=dilation,
                bias=False,
            ),
            nn.BatchNorm2d(out_channels),
            nn.ReLU(inplace=True),
        )


class ASPPPooling(nn.Module):
    def __init__(self, in_channels: int, out_channels: int) -> None:
        super().__init__()
        self.pool = nn.Sequential(
            nn.AdaptiveAvgPool2d(1),
            nn.Conv2d(in_channels, out_channels, kernel_size=1, bias=False),
            nn.BatchNorm2d(out_channels),
            nn.ReLU(inplace=True),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        size = x.shape[-2:]
        out = self.pool(x)
        return F.interpolate(out, size=size, mode="bilinear", align_corners=False)


class ASPP(nn.Module):
    """Atrous Spatial Pyramid Pooling module across multiple dilation rates."""

    def __init__(
        self,
        in_channels: int,
        out_channels: int = 256,
        atrous_rates: Sequence[int] = (6, 12, 18),
        dropout_rate: float = 0.1,
    ) -> None:
        super().__init__()
        branches: list[nn.Module] = [
            nn.Sequential(
                nn.Conv2d(in_channels, out_channels, kernel_size=1, bias=False),
                nn.BatchNorm2d(out_channels),
                nn.ReLU(inplace=True),
            )
        ]
        for rate in atrous_rates:
            branches.append(ASPPConv(in_channels, out_channels, dilation=int(rate)))
        branches.append(ASPPPooling(in_channels, out_channels))
        self.convs = nn.ModuleList(branches)

        proj_layers: list[nn.Module] = [
            nn.Conv2d(len(branches) * out_channels, out_channels, kernel_size=1, bias=False),
            nn.BatchNorm2d(out_channels),
            nn.ReLU(inplace=True),
        ]
        if dropout_rate > 0.0:
            proj_layers.append(nn.Dropout2d(p=dropout_rate))
        self.project = nn.Sequential(*proj_layers)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        feats = [conv(x) for conv in self.convs]
        return self.project(torch.cat(feats, dim=1))


class DeepLabV3Plus(nn.Module):
    """
    DeepLabV3+ encoder-decoder segmentation network with dilated ResNet backbone and ASPP.

    Supports:
      - backbone="resnet34" (lightweight CPU/edge friendly, 512 high-level / 64 low-level ch)
      - backbone="resnet50" (higher capacity, 2048 high-level / 256 low-level ch)
      - output_stride=16 or 8 (controls dilation in later ResNet stages)
    """

    def __init__(
        self,
        num_classes: int = 4,
        backbone: str = "resnet34",
        pretrained: bool = False,
        output_stride: int = 16,
        aspp_channels: int = 128,
        low_level_proj_channels: int = 48,
        atrous_rates: Sequence[int] = (6, 12, 18),
        dropout_rate: float = 0.1,
    ) -> None:
        super().__init__()
        if output_stride not in (8, 16):
            raise ValueError("`output_stride` must be 8 or 16.")

        self.num_classes = num_classes
        self.backbone_name = backbone.lower().strip()
        self.output_stride = output_stride

        replace_stride = [False, output_stride == 8, True]
        if self.backbone_name == "resnet34":
            # torchvision resnet34 uses BasicBlock which only supports dilation=1 in standard build;
            # we convert layer3/layer4 strided convs into dilated convs safely below.
            weights = ResNet34_Weights.DEFAULT if pretrained else None
            enc = resnet34(weights=weights)
            low_ch, high_ch = 64, 512
            if output_stride == 8:
                self._make_dilated_stage(enc.layer3, dilation=2)
                self._make_dilated_stage(enc.layer4, dilation=4)
            else:
                self._make_dilated_stage(enc.layer4, dilation=2)
        elif self.backbone_name == "resnet50":
            weights = ResNet50_Weights.DEFAULT if pretrained else None
            enc = resnet50(weights=weights, replace_stride_with_dilation=replace_stride)
            low_ch, high_ch = 256, 2048
        else:
            raise ValueError(f"Unsupported DeepLabV3+ backbone: {backbone}. Choose 'resnet34' or 'resnet50'.")

        self.stem = nn.Sequential(enc.conv1, enc.bn1, enc.relu)
        self.maxpool = enc.maxpool
        self.layer1 = enc.layer1
        self.layer2 = enc.layer2
        self.layer3 = enc.layer3
        self.layer4 = enc.layer4

        # Scale ASPP rates appropriately if output_stride=8
        effective_rates = tuple(r * 2 if output_stride == 8 else r for r in atrous_rates)
        self.aspp = ASPP(
            in_channels=high_ch,
            out_channels=aspp_channels,
            atrous_rates=effective_rates,
            dropout_rate=dropout_rate,
        )

        self.low_level_proj = nn.Sequential(
            nn.Conv2d(low_ch, low_level_proj_channels, kernel_size=1, bias=False),
            nn.BatchNorm2d(low_level_proj_channels),
            nn.ReLU(inplace=True),
        )

        self.decoder = nn.Sequential(
            nn.Conv2d(
                aspp_channels + low_level_proj_channels,
                aspp_channels,
                kernel_size=3,
                padding=1,
                bias=False,
            ),
            nn.BatchNorm2d(aspp_channels),
            nn.ReLU(inplace=True),
            nn.Dropout2d(p=dropout_rate) if dropout_rate > 0.0 else nn.Identity(),
            nn.Conv2d(aspp_channels, aspp_channels, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm2d(aspp_channels),
            nn.ReLU(inplace=True),
            nn.Conv2d(aspp_channels, num_classes, kernel_size=1),
        )

        init_weights_he(self.aspp)
        init_weights_he(self.low_level_proj)
        init_weights_he(self.decoder)

    @staticmethod
    def _make_dilated_stage(stage: nn.Sequential, dilation: int) -> None:
        """Replace stride-2 downsampling in a ResNet BasicBlock stage with dilated convolutions."""
        for idx, block in enumerate(stage):
            if idx == 0:
                if hasattr(block, "conv1") and block.conv1.stride == (2, 2):
                    block.conv1.stride = (1, 1)
                if block.downsample is not None:
                    for mod in block.downsample:
                        if isinstance(mod, nn.Conv2d) and mod.stride == (2, 2):
                            mod.stride = (1, 1)
            if hasattr(block, "conv2"):
                block.conv2.dilation = (dilation, dilation)
                block.conv2.padding = (dilation, dilation)

    def forward_with_features(self, x: torch.Tensor) -> Tuple[torch.Tensor, Dict[str, object]]:
        input_size = x.shape[-2:]
        s0 = self.stem(x)
        low_level = self.layer1(self.maxpool(s0))  # /4
        s2 = self.layer2(low_level)
        s3 = self.layer3(s2)
        high_level = self.layer4(s3)

        aspp_out = self.aspp(high_level)
        aspp_up = F.interpolate(aspp_out, size=low_level.shape[-2:], mode="bilinear", align_corners=False)

        low_proj = self.low_level_proj(low_level)
        fused = torch.cat([aspp_up, low_proj], dim=1)
        dec_out = self.decoder(fused)
        logits = F.interpolate(dec_out, size=input_size, mode="bilinear", align_corners=False)

        return logits, {
            "encoder_shapes": [tuple(s0.shape), tuple(low_level.shape), tuple(s2.shape), tuple(s3.shape)],
            "bottleneck_shape": tuple(aspp_out.shape),
            "decoder_shapes": [tuple(fused.shape), tuple(logits.shape)],
        }

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        logits, _ = self.forward_with_features(x)
        return logits
