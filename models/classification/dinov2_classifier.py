"""
RoadHealth AI — Meta DINOv2 Feature Extractor + Road Defect Classification Head (Zero YOLO).

Uses Apache-2.0 licensed `dinov2_vits14` (21M params, 384-d embeddings) via local
`third_party/dinov2` (with pretrained weights from PyTorch Hub) connected to a
lightweight MLP head supporting both 6-class softmax and multi-label sigmoid outputs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import torch
import torch.nn as nn
import torch.nn.functional as F

from models.road_defect_cnn import ID_TO_CLASS, ROAD_HEALTH_CLASSES, ROAD_HEALTH_DISPLAY_NAMES

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DINOV2_LOCAL_REPO = ROOT_DIR / "third_party" / "dinov2"


class DINOv2ClassificationHead(nn.Module):
    def __init__(self, in_dim: int = 384, num_classes: int = 6, dropout: float = 0.25) -> None:
        super().__init__()
        self.net = nn.Sequential(
            nn.LayerNorm(in_dim),
            nn.Dropout(dropout),
            nn.Linear(in_dim, 256),
            nn.GELU(),
            nn.LayerNorm(256),
            nn.Dropout(dropout * 0.6),
            nn.Linear(256, num_classes),
        )

    def forward(self, feat: torch.Tensor) -> torch.Tensor:
        return self.net(feat)


class DINOv2RoadClassifier(nn.Module):
    """
    Meta DINOv2 ViT-S/14 backbone + trainable MLP head for 6-class road defect classification.
    Input image size must be divisible by 14 (e.g., 224x224 or 168x168).
    """

    def __init__(
        self,
        backbone_name: str = "dinov2_vits14",
        num_classes: int = 6,
        pretrained: bool = True,
        freeze_backbone: bool = True,
    ) -> None:
        super().__init__()
        self.backbone_name = backbone_name
        self.num_classes = num_classes
        if DINOV2_LOCAL_REPO.exists():
            self.backbone = torch.hub.load(
                str(DINOV2_LOCAL_REPO),
                backbone_name,
                source="local",
                pretrained=pretrained,
            )
        else:
            self.backbone = torch.hub.load("facebookresearch/dinov2", backbone_name, pretrained=pretrained)

        embed_dim = getattr(self.backbone, "embed_dim", 384)
        self.head = DINOv2ClassificationHead(in_dim=embed_dim, num_classes=num_classes)

        if freeze_backbone:
            for p in self.backbone.parameters():
                p.requires_grad = False
            self.backbone.eval()

    @torch.inference_mode()
    def extract_features(self, x: torch.Tensor) -> torch.Tensor:
        self.backbone.eval()
        return self.backbone(x)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        with torch.no_grad():
            feat = self.backbone(x)
        return self.head(feat)

    @torch.inference_mode()
    def predict_proba(self, x: torch.Tensor) -> torch.Tensor:
        self.eval()
        return F.softmax(self.forward(x), dim=1)

    @torch.inference_mode()
    def predict_multilabel(self, x: torch.Tensor) -> torch.Tensor:
        self.eval()
        return torch.sigmoid(self.forward(x))

    @torch.inference_mode()
    def predict_dict(self, x: torch.Tensor) -> List[Dict[str, Any]]:
        logits = self.forward(x)
        probs = F.softmax(logits, dim=1).cpu().numpy()
        ml_probs = torch.sigmoid(logits).cpu().numpy()
        out: List[Dict[str, Any]] = []
        for row, ml_row in zip(probs, ml_probs):
            top_idx = int(row.argmax())
            top_name = ID_TO_CLASS.get(top_idx, f"class_{top_idx}")
            active_multilabel = [
                ID_TO_CLASS[i] for i in range(1, len(ml_row)) if ml_row[i] >= 0.45
            ]
            out.append(
                {
                    "class_id": top_idx,
                    "class_name": top_name,
                    "display_name": ROAD_HEALTH_DISPLAY_NAMES.get(top_name, top_name),
                    "confidence": round(float(row[top_idx]), 4),
                    "probabilities": {
                        ID_TO_CLASS.get(i, f"class_{i}"): round(float(row[i]), 4)
                        for i in range(len(row))
                    },
                    "multilabel_probabilities": {
                        ID_TO_CLASS.get(i, f"class_{i}"): round(float(ml_row[i]), 4)
                        for i in range(len(ml_row))
                    },
                    "active_defects": active_multilabel,
                }
            )
        return out
