"""
RoadHealth AI — Stage 3 Segmentation Wrapper with Centralized Threshold & Diagnostics (Zero YOLO).

Centralizes the Stage 3 defect segmentation threshold (resolved from checkpoint metadata
`optimal_threshold` or `ROADHEALTH_SEG_THRESHOLD`, e.g. `0.35` for DFF-SegFormer) and
records complete per-request segmentation diagnostics without double-thresholding or
silently substituting bounding boxes for missing masks.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import torch
import torchvision.transforms.functional as TF


def resolve_segmentation_threshold(
    arch: str,
    ckpt: Optional[Dict[str, Any]] = None,
    explicit_threshold: Optional[float] = None,
) -> float:
    """
    Single centralized threshold resolver for Stage 3 defect segmentation.
    Priority:
      1. `ROADHEALTH_SEG_THRESHOLD` environment variable (if set)
      2. `explicit_threshold` (if passed)
      3. Checkpoint `optimal_threshold` metadata (e.g., 0.35 for `dff_segformer_best.pth`)
      4. Architecture default (`0.35` for `dff_segformer`, `0.50` for `resnet34_unet`/`segnet`, `0.70` for legacy `unet`)
    """
    env_val = os.getenv("ROADHEALTH_SEG_THRESHOLD")
    if env_val is not None and env_val.strip() != "":
        return float(env_val)
    if explicit_threshold is not None:
        return float(explicit_threshold)
    if ckpt is not None and "optimal_threshold" in ckpt:
        return float(ckpt["optimal_threshold"])
    key = arch.lower().strip()
    if key in ("dff_segformer", "dff-segformer"):
        return 0.35
    if key in ("resnet34_unet", "resnet34-unet", "segnet", "road_segnet"):
        return 0.50
    return 0.70


class GatedUNetSegmenter:
    """
    Production Stage 3 Segmenter wrapper (supports DFF-SegFormer, ResNet34-UNet, SegNet, U-Net):
      - Single centralized threshold `self.tau` (no double thresholding)
      - Clean Road Gate (bypasses segmentation on verified clean/fresh roads)
      - Road-ROI intersection (never counts pixels outside Stage 0 road mask)
      - Complete per-request segmentation diagnostics
    """

    def __init__(
        self,
        checkpoint_path: Optional[Path] = None,
        device: str = "cpu",
        img_size: int = 192,
        confidence_threshold: Optional[float] = None,
        clean_road_gate: float = 0.65,
        arch: str = "unet",
        det_conf_threshold: float = 0.35,
    ) -> None:
        self.device = torch.device(device)
        self.img_size = img_size
        self.clean_road_gate = float(clean_road_gate)
        self.arch = arch
        self.det_conf_threshold = float(det_conf_threshold)
        self.checkpoint_path = str(checkpoint_path) if checkpoint_path is not None else None

        from models.segmentation.architectures import build_segmentation_model

        self.model = build_segmentation_model(arch, pretrained=False).to(self.device)
        self.loaded = False
        ckpt: Optional[Dict[str, Any]] = None
        if checkpoint_path is not None and Path(checkpoint_path).exists():
            ckpt = torch.load(str(checkpoint_path), map_location=self.device, weights_only=False)
            self.model.load_state_dict(ckpt["model_state_dict"])
            self.img_size = int(ckpt.get("img_size", img_size))
            self.model.eval()
            self.loaded = True

        self.tau = resolve_segmentation_threshold(self.arch, ckpt=ckpt, explicit_threshold=confidence_threshold)

    @staticmethod
    def should_bypass_for_clean_road(stage1b_probs: Optional[Dict[str, float]], threshold: float = 0.65) -> bool:
        """Return True if Stage 1B predicts `clean_road` or `fresh_road` above threshold."""
        if not stage1b_probs:
            return False
        p_clean = float(stage1b_probs.get("clean_road", 0.0))
        p_fresh = float(stage1b_probs.get("fresh_road", 0.0))
        return max(p_clean, p_fresh) > threshold or (p_clean + p_fresh) > threshold

    @torch.inference_mode()
    def predict_probabilities(self, img_rgb: np.ndarray) -> Tuple[np.ndarray, Tuple[int, int]]:
        """Run Stage 3 model once and return full-resolution float32 probability map in [0, 1]."""
        h, w = img_rgb.shape[:2]
        resized = cv2.resize(img_rgb, (self.img_size, self.img_size), interpolation=cv2.INTER_AREA)
        t = TF.to_tensor(resized)
        t = TF.normalize(t, mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]).unsqueeze(0).to(self.device)
        logits = self.model(t)
        prob_small = torch.sigmoid(logits).squeeze().cpu().numpy().astype(np.float32)
        prob_full = cv2.resize(prob_small, (w, h), interpolation=cv2.INTER_LINEAR)
        return np.clip(prob_full, 0.0, 1.0), (self.img_size, self.img_size)

    @torch.inference_mode()
    def segment(
        self,
        img_rgb: np.ndarray,
        road_roi_mask: np.ndarray,
        verified_detections: Optional[List[Dict[str, Any]]] = None,
        stage1b_probs: Optional[Dict[str, float]] = None,
        precomputed_prob_map: Optional[np.ndarray] = None,
    ) -> Tuple[np.ndarray, np.ndarray, bool, Dict[str, Any]]:
        """
        Run Stage 3 segmentation using the single centralized threshold `self.tau`.

        Returns:
            (binary_mask_uint8, prob_map_in_road_float32, bypassed_clean_gate, diagnostics_dict)
        """
        h, w = img_rgb.shape[:2]
        roi_bool = road_roi_mask > 0
        road_pixels = int(roi_bool.sum())
        empty_mask = np.zeros((h, w), dtype=np.uint8)
        empty_prob = np.zeros((h, w), dtype=np.float32)

        def _build_diag(
            prob_raw: np.ndarray,
            damaged_before: int,
            damaged_after: int,
            damaged_in_road: int,
            empty_reason: Optional[str],
        ) -> Dict[str, Any]:
            cov_pct = round((float(damaged_in_road) / max(1.0, float(road_pixels))) * 100.0, 2)
            return {
                "model_name": self.arch,
                "checkpoint_path": self.checkpoint_path,
                "threshold": round(float(self.tau), 4),
                "input_dimensions": {"width": self.img_size, "height": self.img_size},
                "output_dimensions": {"width": w, "height": h},
                "min_probability": round(float(prob_raw.min()), 4) if prob_raw.size else 0.0,
                "max_probability": round(float(prob_raw.max()), 4) if prob_raw.size else 0.0,
                "mean_probability": round(float(prob_raw.mean()), 4) if prob_raw.size else 0.0,
                "damaged_pixels_before_post": int(damaged_before),
                "damaged_pixels_after_post": int(damaged_after),
                "road_pixels": int(road_pixels),
                "damaged_pixels_inside_road": int(damaged_in_road),
                "final_damage_coverage_pct": cov_pct,
                "empty_reason": empty_reason,
            }

        if not self.loaded:
            return empty_mask, empty_prob, False, _build_diag(empty_prob, 0, 0, 0, "segmenter_checkpoint_not_loaded")

        # 1. Clean Road Gate: bypass Stage 3 on confirmed clean/fresh roads when no defects exist
        valid_dets = [
            d for d in (verified_detections or [])
            if float(d.get("confidence", 0.0)) >= self.det_conf_threshold
        ]
        if self.should_bypass_for_clean_road(stage1b_probs, self.clean_road_gate) and len(valid_dets) == 0:
            return empty_mask, empty_prob, True, _build_diag(empty_prob, 0, 0, 0, "clean_road_gate_bypassed")

        # 2. Obtain raw probabilities (reusing precomputed map if provided to avoid duplicate inference)
        if precomputed_prob_map is not None:
            prob_raw = (
                cv2.resize(precomputed_prob_map.astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
                if precomputed_prob_map.shape[:2] != (h, w)
                else precomputed_prob_map.astype(np.float32)
            )
        else:
            prob_raw, _ = self.predict_probabilities(img_rgb)

        # Single threshold application (before road-masking and post-processing)
        raw_bin = (prob_raw >= self.tau)
        damaged_before_post = int(raw_bin.sum())

        prob_in_road = prob_raw * roi_bool.astype(np.float32)
        road_bin = raw_bin & roi_bool

        # If no verified detections exist AND road is predicted clean/low-distress, do not emit stray mask noise
        if not valid_dets:
            return empty_mask, prob_in_road, False, _build_diag(
                prob_raw, damaged_before_post, 0, 0, "no_verified_detections_above_threshold"
            )

        # 3. Post-processing: morphological noise removal + detection-aware refinement (NO double thresholding!)
        post_mask = road_bin.astype(np.uint8)
        if post_mask.sum() > 0:
            k_open = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
            post_mask = cv2.morphologyEx(post_mask, cv2.MORPH_OPEN, k_open)
            post_mask = (post_mask > 0).astype(np.uint8) & roi_bool.astype(np.uint8)

        # Lightly refine thin cracks inside verified crack boxes using Black-Hat gated by model probability
        for det in valid_dets:
            box = det.get("box") or det.get("bbox")
            if not box or len(box) != 4:
                continue
            x1, y1, x2, y2 = [int(round(v)) for v in box]
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(w, x2), min(h, y2)
            if x2 - x1 < 6 or y2 - y1 < 6:
                continue
            cls_name = str(det.get("class_name") or det.get("class") or "").lower()
            if "crack" in cls_name:
                patch_rgb = img_rgb[y1:y2, x1:x2]
                patch_prob = prob_in_road[y1:y2, x1:x2]
                patch_roi = roi_bool[y1:y2, x1:x2]
                lab_l = cv2.cvtColor(patch_rgb, cv2.COLOR_RGB2LAB)[:, :, 0]
                k = max(5, (min(y2 - y1, x2 - x1) // 10) | 1)
                bh = cv2.morphologyEx(lab_l, cv2.MORPH_BLACKHAT, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
                bh_mask = (bh > 32) & patch_roi & (patch_prob >= max(0.20, self.tau * 0.75))
                post_mask[y1:y2, x1:x2] |= bh_mask.astype(np.uint8)

        final_in_road = (post_mask > 0) & roi_bool
        damaged_after_post = int(final_in_road.sum())
        empty_reason = None
        if damaged_after_post == 0:
            if float(prob_in_road.max()) < self.tau:
                empty_reason = f"max_road_prob_{prob_in_road.max():.4f}_below_threshold_{self.tau:.2f}"
            else:
                empty_reason = "removed_by_morphological_noise_filter"

        diag = _build_diag(prob_raw, damaged_before_post, damaged_after_post, damaged_after_post, empty_reason)
        return final_in_road.astype(np.uint8), prob_in_road, False, diag
