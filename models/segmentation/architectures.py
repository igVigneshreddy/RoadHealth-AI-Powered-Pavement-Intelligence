"""
RoadHealth AI — Stage 3 Segmentation Architectures (Zero YOLO).

Unified binary road-damage segmentation models for controlled benchmarking:
  1. Custom UNet (existing baseline from `models/segmentation/unet.py`)
  2. DFFSegFormerAdapter (adapted from `third_party/DFF-SegFormer`)
  3. ResNet34UNet (adapted from `third_party/crack-detection` using pure Torchvision ResNet34)
  4. RoadSegNet (adapted from `third_party/pothole-segmentation` SegNet)

All models take `(B, 3, H, W)` ImageNet-normalized tensors and output `(B, 1, H, W)` logits.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Tuple

import torch
import torch.nn as nn
import torch.nn.functional as F
from torchvision.models import ResNet34_Weights, resnet34
from torchvision.ops import Conv2dNormActivation

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
THIRD_PARTY_DFF = ROOT_DIR / "third_party" / "DFF-SegFormer"


class ConvBlock(nn.Module):
    def __init__(self, in_ch: int, out_ch: int, layers: int = 2) -> None:
        super().__init__()
        blocks = [
            Conv2dNormActivation(
                in_channels=in_ch if i == 0 else out_ch,
                out_channels=out_ch,
                kernel_size=3,
                norm_layer=nn.BatchNorm2d,
                activation_layer=nn.LeakyReLU,
            )
            for i in range(layers)
        ]
        self.net = nn.Sequential(*blocks)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x)


class RoadSegNet(nn.Module):
    """
    Adapted from `third_party/pothole-segmentation/pothole_seg.ipynb` (SegNet with
    MaxPool2d/MaxUnpool2d pooling indices). Scaled channel widths (base=32) for
    practical CPU inference while preserving the exact 5-stage SegNet topology.
    """

    def __init__(self, in_channels: int = 3, num_classes: int = 1, base_ch: int = 32) -> None:
        super().__init__()
        c1, c2, c3, c4 = base_ch, base_ch * 2, base_ch * 4, base_ch * 8
        self.enc1 = ConvBlock(in_channels, c1, layers=2)
        self.mp1 = nn.MaxPool2d(2, 2, return_indices=True)
        self.enc2 = ConvBlock(c1, c2, layers=2)
        self.mp2 = nn.MaxPool2d(2, 2, return_indices=True)
        self.enc3 = ConvBlock(c2, c3, layers=3)
        self.mp3 = nn.MaxPool2d(2, 2, return_indices=True)
        self.enc4 = ConvBlock(c3, c4, layers=3)
        self.mp4 = nn.MaxPool2d(2, 2, return_indices=True)

        self.unpool4 = nn.MaxUnpool2d(2, 2)
        self.dec4 = ConvBlock(c4, c3, layers=3)
        self.unpool3 = nn.MaxUnpool2d(2, 2)
        self.dec3 = ConvBlock(c3, c2, layers=3)
        self.unpool2 = nn.MaxUnpool2d(2, 2)
        self.dec2 = ConvBlock(c2, c1, layers=2)
        self.unpool1 = nn.MaxUnpool2d(2, 2)
        self.dec1 = ConvBlock(c1, c1, layers=2)
        self.head = nn.Conv2d(c1, num_classes, kernel_size=1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        e1 = self.enc1(x)
        s1 = e1.size()
        p1, i1 = self.mp1(e1)

        e2 = self.enc2(p1)
        s2 = e2.size()
        p2, i2 = self.mp2(e2)

        e3 = self.enc3(p2)
        s3 = e3.size()
        p3, i3 = self.mp3(e3)

        e4 = self.enc4(p3)
        s4 = e4.size()
        p4, i4 = self.mp4(e4)

        d4 = self.dec4(self.unpool4(p4, i4, output_size=s4))
        d3 = self.dec3(self.unpool3(d4, i3, output_size=s3))
        d2 = self.dec2(self.unpool2(d3, i2, output_size=s2))
        d1 = self.dec1(self.unpool1(d2, i1, output_size=s1))
        return self.head(d1)


class _DecoderBlock(nn.Module):
    def __init__(self, in_ch: int, skip_ch: int, out_ch: int) -> None:
        super().__init__()
        self.conv = nn.Sequential(
            nn.Conv2d(in_ch + skip_ch, out_ch, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm2d(out_ch),
            nn.ReLU(inplace=True),
            nn.Conv2d(out_ch, out_ch, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm2d(out_ch),
            nn.ReLU(inplace=True),
        )

    def forward(self, x: torch.Tensor, skip: torch.Tensor | None = None) -> torch.Tensor:
        if skip is not None:
            x = F.interpolate(x, size=skip.shape[-2:], mode="bilinear", align_corners=False)
            x = torch.cat([x, skip], dim=1)
        return self.conv(x)


class ResNet34UNet(nn.Module):
    """
    Pure-Torchvision adaptation of `third_party/crack-detection` (U-Net with pretrained
    ResNet34 encoder). Uses ImageNet-pretrained ResNet34 skip stages (64, 64, 128, 256, 512)
    with bilinear U-Net decoder for crisp crack & pothole boundary recovery.
    """

    def __init__(self, num_classes: int = 1, pretrained: bool = True) -> None:
        super().__init__()
        weights = ResNet34_Weights.DEFAULT if pretrained else None
        enc = resnet34(weights=weights)
        self.stem = nn.Sequential(enc.conv1, enc.bn1, enc.relu)  # /2, 64
        self.maxpool = enc.maxpool                                # /4, 64
        self.layer1 = enc.layer1                                  # /4, 64
        self.layer2 = enc.layer2                                  # /8, 128
        self.layer3 = enc.layer3                                  # /16, 256
        self.layer4 = enc.layer4                                  # /32, 512

        self.dec4 = _DecoderBlock(512, 256, 256)
        self.dec3 = _DecoderBlock(256, 128, 128)
        self.dec2 = _DecoderBlock(128, 64, 64)
        self.dec1 = _DecoderBlock(64, 64, 32)
        self.head = nn.Sequential(
            nn.Conv2d(32, 16, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm2d(16),
            nn.ReLU(inplace=True),
            nn.Conv2d(16, num_classes, kernel_size=1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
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
        out = F.interpolate(d1, size=(h, w), mode="bilinear", align_corners=False)
        return self.head(out)


class DFFSegFormerAdapter(nn.Module):
    """
    Adapter wrapping `third_party/DFF-SegFormer` (`SegFormerFFMLite` with MiT-B0 backbone,
    Semantic FPN decoder, High-Resolution Detail Branch, and FFM-Lite gated fusion)
    for 1-channel binary road-defect segmentation.
    """

    def __init__(self, num_classes: int = 1) -> None:
        super().__init__()
        import importlib.util
        import types

        seg_dir = THIRD_PARTY_DFF / "models" / "segformer"
        pkg_name = "_dff_segformer_pkg"
        if pkg_name not in sys.modules:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [str(seg_dir)]
            sys.modules[pkg_name] = pkg

        bb_name = f"{pkg_name}.backbone"
        if bb_name not in sys.modules:
            spec_bb = importlib.util.spec_from_file_location(bb_name, seg_dir / "backbone.py")
            mod_bb = importlib.util.module_from_spec(spec_bb)
            sys.modules[bb_name] = mod_bb
            spec_bb.loader.exec_module(mod_bb)

        ffm_name = f"{pkg_name}.segformer_ffmlite"
        if ffm_name not in sys.modules:
            spec_ffm = importlib.util.spec_from_file_location(ffm_name, seg_dir / "segformer_ffmlite.py")
            mod_ffm = importlib.util.module_from_spec(spec_ffm)
            sys.modules[ffm_name] = mod_ffm
            spec_ffm.loader.exec_module(mod_ffm)
        else:
            mod_ffm = sys.modules[ffm_name]

        # DFF-SegFormer outputs 2-class logits dict['out'] = (B, 2, H, W)
        self.core = mod_ffm.SegFormer(num_classes=2, phi="b0", pretrained=False)
        self.num_classes = num_classes

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = self.core(x)
        logits2 = out["out"] if isinstance(out, dict) else out
        # Convert 2-class [bg, fg] logits to single binary logit (fg - bg)
        return (logits2[:, 1:2] - logits2[:, 0:1])


def build_segmentation_model(arch: str, pretrained: bool = True) -> nn.Module:
    key = arch.lower().strip()
    if key in ("unet", "custom_unet"):
        from models.segmentation.unet import UNet
        return UNet(in_channels=3, num_classes=1)
    if key in ("resnet34_unet", "resnet34-unet"):
        return ResNet34UNet(num_classes=1, pretrained=pretrained)
    if key in ("segnet", "road_segnet"):
        return RoadSegNet(in_channels=3, num_classes=1, base_ch=32)
    if key in ("dff_segformer", "dff-segformer"):
        return DFFSegFormerAdapter(num_classes=1)
    raise ValueError(f"Unknown segmentation arch: {arch}")
