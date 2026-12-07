"""
Road-vs-Non-Road Verification & Anti-Photobombing Gate (`src/pipeline/road_gate.py`).

Prevents:
  1. Random non-road photos (indoor desks, walls, keyboards, food, sky, grass, covered lens).
  2. Photobombing / selfies / people or hands obstructing the camera or standing over the road.
  3. Non-road clutter leaking into live camera analysis (returns a strict road-only mask).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

import cv2
import numpy as np


def estimate_skin_occlusion_pct(bgr: np.ndarray) -> float:
    """
    Estimate fraction of frame containing exposed human skin tones (selfies, hands/fingers
    covering or photobombing the lens) in YCrCb space.
    """
    if bgr is None or bgr.size == 0:
        return 0.0
    small = cv2.resize(bgr, (160, 120), interpolation=cv2.INTER_AREA)
    ycrcb = cv2.cvtColor(small, cv2.COLOR_BGR2YCrCb)
    y, cr, cb = ycrcb[:, :, 0], ycrcb[:, :, 1], ycrcb[:, :, 2]
    skin = (y > 60) & (cr >= 135) & (cr <= 178) & (cb >= 80) & (cb <= 128)
    # Require contiguous foreground skin blob (ignore tiny warm asphalt pebbles)
    skin_u8 = skin.astype(np.uint8)
    skin_u8 = cv2.morphologyEx(skin_u8, cv2.MORPH_OPEN, np.ones((5, 5), dtype=np.uint8))
    return round(float(np.mean(skin_u8 > 0)) * 100.0, 2)


def evaluate_road_and_photobomb_gate(
    bgr: np.ndarray,
    road_mask: np.ndarray,
    obstacle_mask: Optional[np.ndarray] = None,
    ignored_objects: Optional[Sequence[str]] = None,
    stage0_stats: Optional[Dict[str, Any]] = None,
    suitability: Optional[Dict[str, Any]] = None,
    min_road_pct: float = 10.0,
    max_person_pct: float = 18.0,
    max_skin_pct: float = 28.0,
) -> Dict[str, Any]:
    """
    Determine whether the input frame is a valid, unobstructed road surface suitable
    for pavement distress & LiDAR 3D analysis.
    """
    ignored = list(ignored_objects or [])
    stats = dict(stage0_stats or {})

    road_pct = float(np.mean(road_mask > 0)) * 100.0 if road_mask is not None and road_mask.size > 0 else 0.0
    obstacle_pct = (
        float(np.mean(obstacle_mask > 0)) * 100.0
        if obstacle_mask is not None and obstacle_mask.size > 0
        else float(stats.get("obstacle_pct", 0.0))
    )
    person_pct = float(stats.get("person_pct", 0.0))
    mean_road_prob = float(stats.get("mean_road_prob", 1.0 if road_pct >= min_road_pct else 0.0))
    p90_road_prob = float(stats.get("p90_road_prob", 1.0 if road_pct >= min_road_pct else 0.0))

    skin_pct = estimate_skin_occlusion_pct(bgr)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    brightness = float(np.mean(gray))
    contrast_std = float(np.std(gray))
    lap_var = float(cv2.Laplacian(cv2.resize(gray, (224, 224)), cv2.CV_64F).var())

    has_person_obj = any(obj in ("person", "rider") for obj in ignored) or person_pct >= 1.5
    photobomb_blocked = False
    is_road = True
    rejection_reason: Optional[str] = None
    gate_status = "road_ok"

    # 1. Selfie / Photobombing / Human foreground intrusion check (checked before flat-surface guard)
    if person_pct >= max_person_pct or skin_pct >= 55.0 or (skin_pct >= max_skin_pct and p90_road_prob < 0.35):
        is_road = False
        photobomb_blocked = True
        gate_status = "photobomb_blocked"
        rejection_reason = (
            "Photobombing / person detected in front of camera — move people out of frame and point strictly at the road."
        )

    # 2. Covered / pitch-black / completely flat blank lens check
    elif brightness < 12.0 or (contrast_std < 4.5 and p90_road_prob < 0.35):
        is_road = False
        gate_status = "not_road"
        rejection_reason = "Camera lens obstructed, too dark, or featureless surface — no road pavement visible."

    # 3. Stage 1A CustomRoadCNN suitability + extreme blur check
    elif suitability is not None and (not suitability.get("is_suitable", True)) and float(suitability.get("unsuitable_confidence", 0.0)) > 0.80:
        is_road = False
        gate_status = "not_road"
        rejection_reason = (
            "Non-road or excessively blurry image rejected — please capture a clear view of the pavement surface."
        )

    # 4. Semantic Road Surface Gate (Cityscapes road probability + visible road area)
    elif road_pct < min_road_pct or (p90_road_prob < 0.14 and mean_road_prob < 0.06):
        is_road = False
        if has_person_obj or skin_pct >= 15.0:
            photobomb_blocked = True
            gate_status = "photobomb_blocked"
            rejection_reason = (
                "Frame blocked by person / foreground objects — point camera directly at the road surface."
            )
        else:
            gate_status = "not_road"
            rejection_reason = (
                f"No road pavement detected (road area {road_pct:.1f}%). Only genuine road scenes are analyzed."
            )

    # Minor bystander / vehicle in periphery: keep road_ok, mask them out strictly
    photobomb_masked = bool(is_road and (has_person_obj or obstacle_pct >= 1.0))

    return {
        "is_road": is_road,
        "gate_status": gate_status,
        "photobomb_blocked": photobomb_blocked,
        "photobomb_masked": photobomb_masked,
        "rejection_reason": rejection_reason,
        "road_surface_pct": round(road_pct, 2),
        "person_pct": round(person_pct, 2),
        "obstacle_pct": round(obstacle_pct, 2),
        "skin_occlusion_pct": skin_pct,
        "mean_road_prob": round(mean_road_prob, 4),
        "p90_road_prob": round(p90_road_prob, 4),
        "sharpness_score": round(lap_var, 2),
        "ignored_objects": ignored,
    }
