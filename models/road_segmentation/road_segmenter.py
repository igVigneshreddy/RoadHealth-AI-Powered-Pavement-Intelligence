"""
RoadHealth AI — Stage 0: Dedicated Road-Region Semantic Segmentation (Cityscapes SegFormer-B0).

Replaces reliance on VOC-pretrained LRASPP (which has NO road class) with NVIDIA's
SegFormer-B0 fine-tuned on Cityscapes (`nvidia/segformer-b0-finetuned-cityscapes-512-1024`,
3.7M parameters), which explicitly segments 19 driving-scene classes including:
  - Class 0: road (drivable pavement surface)
  - Class 1: sidewalk
  - Class 2-7: building, wall, fence, pole, traffic light, traffic sign
  - Class 8-9: vegetation, terrain
  - Class 10: sky
  - Class 11-18: person, rider, car, truck, bus, train, motorcycle, bicycle

Includes:
  1. Explicit sky / vegetation / building / obstacle exclusion (never leaks into sky/clouds).
  2. Bottom-anchored connected-component filtering (removes disconnected floating sky blobs).
  3. Interior road-hole filling BEFORE obstacle subtraction (prevents dark potholes, waterlogged
     cavities, and wide broken cracks inside the road from being cut out as non-road!).
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image

CITYSCAPES_CLASSES = [
    "road", "sidewalk", "building", "wall", "fence", "pole",
    "traffic light", "traffic sign", "vegetation", "terrain", "sky",
    "person", "rider", "car", "truck", "bus", "train", "motorcycle", "bicycle",
]

# Dynamic/foreground obstacle class IDs in Cityscapes
OBSTACLE_IDS = {11, 12, 13, 14, 15, 16, 17, 18}
# Hard non-road background classes (building, vegetation, sky)
HARD_NON_ROAD_IDS = {2, 8, 10}


def _fill_interior_holes(mask_u8: np.ndarray) -> np.ndarray:
    """Fill interior holes surrounded by road (e.g., potholes/cracks) without crossing outer border."""
    h, w = mask_u8.shape[:2]
    padded = np.zeros((h + 2, w + 2), dtype=np.uint8)
    padded[1:-1, 1:-1] = (mask_u8 > 0).astype(np.uint8) * 255
    ff = padded.copy()
    ff_mask = np.zeros((h + 4, w + 4), dtype=np.uint8)
    cv2.floodFill(ff, ff_mask, (0, 0), 128)
    filled = (ff != 128).astype(np.uint8)[1:-1, 1:-1]
    return filled


def _keep_bottom_anchored_components(mask_u8: np.ndarray, anchor_top_ratio: float = 0.55) -> np.ndarray:
    """Retain only connected components that touch the lower portion of the frame (removes sky blobs)."""
    h, w = mask_u8.shape[:2]
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(mask_u8, connectivity=8)
    if num_labels <= 1:
        return mask_u8
    anchor_y = int(h * anchor_top_ratio)
    kept = np.zeros_like(mask_u8)
    min_area = max(64, int(0.005 * h * w))
    for cid in range(1, num_labels):
        area = int(stats[cid, cv2.CC_STAT_AREA])
        top = int(stats[cid, cv2.CC_STAT_TOP])
        height = int(stats[cid, cv2.CC_STAT_HEIGHT])
        bottom = top + height
        if area >= min_area and bottom >= anchor_y:
            kept[labels == cid] = 1
    return kept


class DedicatedRoadSegmenter:
    """
    Stage 0 Dedicated Cityscapes Road Segmenter (SegFormer-B0).
    """

    def __init__(
        self,
        model_id: str = "nvidia/segformer-b0-finetuned-cityscapes-512-1024",
        device: str = "cpu",
        input_size: Tuple[int, int] = (224, 320),  # (H, W)
        road_prob_threshold: float = 0.36,
    ) -> None:
        self.model_id = model_id
        self.device = torch.device(device)
        self.input_size = input_size
        self.road_prob_threshold = float(road_prob_threshold)
        self.model = None
        self.loaded = False
        self.load_error: Optional[str] = None
        self._mean = torch.tensor([0.485, 0.456, 0.406], dtype=torch.float32).view(1, 3, 1, 1)
        self._std = torch.tensor([0.229, 0.224, 0.225], dtype=torch.float32).view(1, 3, 1, 1)
        self._load_model()

    def _load_model(self) -> None:
        try:
            from transformers import SegformerForSemanticSegmentation

            self.model = SegformerForSemanticSegmentation.from_pretrained(self.model_id)
            self.model.to(self.device)
            self.model.eval()
            self.loaded = True
        except Exception as exc:
            self.model = None
            self.loaded = False
            self.load_error = str(exc)

    @torch.inference_mode()
    def segment_road_with_stats(
        self,
        bgr: np.ndarray,
        pil_img: Optional[Image.Image] = None,
    ) -> Tuple[np.ndarray, np.ndarray, List[str], float, Dict[str, Any]]:
        """
        Segment drivable road pixels and non-road foreground obstacles, returning semantic stats
        used by the Road-vs-Non-Road and Anti-Photobombing gates.
        """
        t0 = time.perf_counter()
        h, w = bgr.shape[:2]
        if not self.loaded or self.model is None:
            raise RuntimeError(f"DedicatedRoadSegmenter not loaded: {self.load_error}")

        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        in_h, in_w = self.input_size
        resized = cv2.resize(rgb, (in_w, in_h), interpolation=cv2.INTER_AREA)
        tensor = torch.from_numpy(resized.transpose(2, 0, 1)).float().unsqueeze(0) / 255.0
        tensor = ((tensor - self._mean) / self._std).to(self.device)

        logits = self.model(pixel_values=tensor).logits  # (1, 19, h/4, w/4)
        up_logits = F.interpolate(logits, size=(in_h, in_w), mode="bilinear", align_corners=False)
        probs = torch.softmax(up_logits, dim=1)[0]  # (19, in_h, in_w)
        pred_cls = probs.argmax(dim=0).cpu().numpy()
        road_prob = probs[0].cpu().numpy()      # Class 0 = Road
        sidewalk_prob = probs[1].cpu().numpy()  # Class 1 = Sidewalk (broken asphalt often bleeds here)
        sky_prob = probs[10].cpu().numpy()      # Class 10 = Sky

        # Hard non-road mask: sky, vegetation, buildings
        hard_non_road = np.isin(pred_cls, list(HARD_NON_ROAD_IDS)) | (sky_prob >= 0.22)

        # Foreground obstacles (vehicles, people, cyclists)
        obs_small = np.isin(pred_cls, list(OBSTACLE_IDS)).astype(np.uint8)
        person_mask_small = np.isin(pred_cls, [11, 12])  # person + rider
        person_pct = float(np.mean(person_mask_small)) * 100.0
        obstacle_pct = float(np.mean(obs_small > 0)) * 100.0

        ignored_objects: List[str] = []
        for cid in sorted(OBSTACLE_IDS):
            if float(np.mean(pred_cls == cid)) >= 0.005:
                ignored_objects.append(CITYSCAPES_CLASSES[cid])

        # Initial road mask: Class 0 OR strong road probability, strictly excluding sky/trees/buildings
        road_small = ((pred_cls == 0) | (road_prob >= self.road_prob_threshold)) & (~hard_non_road)

        # Scenic / non-urban highway recovery: in the bottom 55% of frame, if pixels are neither
        # hard_non_road nor obstacles and have combined road+sidewalk prob >= 0.25, include them.
        lower_half = np.zeros((in_h, in_w), dtype=bool)
        lower_half[int(in_h * 0.45):, :] = True
        road_small = road_small | (lower_half & (~hard_non_road) & (obs_small == 0) & ((road_prob + 0.5 * sidewalk_prob) >= 0.25))

        road_small_u8 = road_small.astype(np.uint8)
        k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (17, 17))
        road_small_u8 = cv2.morphologyEx(road_small_u8, cv2.MORPH_CLOSE, k_close)
        road_small_u8 = _fill_interior_holes(road_small_u8)

        # Re-apply hard sky/building/vegetation exclusion and keep only bottom-anchored road components
        road_small_u8[hard_non_road] = 0
        road_small_u8 = _keep_bottom_anchored_components(road_small_u8, anchor_top_ratio=0.55)

        # Upsample masks to original working resolution
        road_mask = cv2.resize(road_small_u8, (w, h), interpolation=cv2.INTER_NEAREST)
        obstacle_mask = cv2.resize(obs_small, (w, h), interpolation=cv2.INTER_NEAREST)

        # Subtract foreground obstacles (vehicles/people) cleanly
        if np.any(obstacle_mask):
            k_dil = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
            obstacle_mask = cv2.dilate(obstacle_mask, k_dil, iterations=1)
            road_mask[obstacle_mask > 0] = 0

        # Semantic stats for Road-vs-Non-Road verification
        lower_road_prob = road_prob[int(in_h * 0.4):, :]
        mean_road_prob = float(np.mean(lower_road_prob))
        p90_road_prob = float(np.percentile(road_prob, 90))
        non_road_scene = float(np.mean(np.isin(pred_cls, [2, 3, 4, 8, 10, 11, 12, 13, 14, 15])))

        # Close-up top-down asphalt macro shot guard ONLY if Cityscapes sees real road signal
        # (prevents non-road indoor/wall/desk/selfie photos from triggering full-frame road recovery)
        if float(np.mean(road_mask > 0)) < 0.15 and non_road_scene < 0.25 and p90_road_prob >= 0.14 and person_pct < 5.0:
            road_mask = (1 - obstacle_mask).astype(np.uint8)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        stats: Dict[str, Any] = {
            "mean_road_prob": round(mean_road_prob, 4),
            "p90_road_prob": round(p90_road_prob, 4),
            "person_pct": round(person_pct, 2),
            "obstacle_pct": round(obstacle_pct, 2),
            "non_road_scene_pct": round(non_road_scene * 100.0, 2),
            "road_coverage_pct": round(float(np.mean(road_mask > 0)) * 100.0, 2),
        }
        return road_mask, obstacle_mask, ignored_objects, elapsed_ms, stats

    @torch.inference_mode()
    def segment_road(
        self,
        bgr: np.ndarray,
        pil_img: Optional[Image.Image] = None,
    ) -> Tuple[np.ndarray, np.ndarray, List[str], float]:
        """
        Segment drivable road pixels and non-road foreground obstacles.

        Returns:
            (road_mask_uint8, obstacle_mask_uint8, ignored_objects_list, elapsed_ms)
        """
        road_mask, obstacle_mask, ignored_objects, elapsed_ms, _ = self.segment_road_with_stats(bgr, pil_img)
        return road_mask, obstacle_mask, ignored_objects, elapsed_ms
