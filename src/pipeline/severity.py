"""
Quantitative Severity & Geometric Extraction Engine (`src/pipeline/severity.py`).

Applies classical OpenCV geometric post-processing on 4-class segmentation masks:
  - Class 0: Background / Healthy Pavement
  - Class 1: Longitudinal & Transverse Cracks -> skeletonization, cumulative length, mean aperture
  - Class 2: Alligator / Fatigue Cracking      -> surface area & connected patches
  - Class 3: Potholes / Localized Surface Loss -> contours, bbox, area, convex hull deficit, eq. diameter

Computes empirical Pavement Distress Index:
  Deduct Value = alpha * (Crack Length) + beta * (Alligator Area) + gamma * (Pothole Area)
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

# BGR overlay colors for OpenCV visualization
CLASS_COLORS_BGR: Dict[int, Tuple[int, int, int]] = {
    0: (0, 0, 0),
    1: (0, 220, 255),   # Yellow: Longitudinal & Transverse Cracks
    2: (0, 140, 255),   # Orange: Alligator / Fatigue Cracking
    3: (60, 60, 240),   # Red: Potholes / Surface Loss
}

CLASS_LABELS: Dict[int, str] = {
    0: "Healthy Pavement",
    1: "Cracks (Long/Trans)",
    2: "Alligator Cracking",
    3: "Pothole",
}


def skeletonize_mask(binary_mask: np.ndarray, max_iters: int = 128) -> np.ndarray:
    """
    Extract a 1-pixel-wide centerline skeleton from a binary crack mask.

    Uses `cv2.ximgproc.thinning` if opencv-contrib is installed, otherwise falls back
    to bounded morphological erosion-based skeletonization (guaranteed finite loop).
    """
    u8 = (binary_mask > 0).astype(np.uint8) * 255
    if int(np.count_nonzero(u8)) == 0:
        return np.zeros_like(u8, dtype=np.uint8)

    if hasattr(cv2, "ximgproc") and hasattr(cv2.ximgproc, "thinning"):
        return cv2.ximgproc.thinning(u8)

    # Standard morphological erosion-based skeletonization (bounded by max_iters)
    img = u8.copy()
    skel = np.zeros_like(img, dtype=np.uint8)
    kernel = cv2.getStructuringElement(cv2.MORPH_CROSS, (3, 3))

    for _ in range(max_iters):
        eroded = cv2.erode(img, kernel)
        opened = cv2.dilate(eroded, kernel)
        subset = cv2.subtract(img, opened)
        skel = cv2.bitwise_or(skel, subset)
        img = eroded
        if int(cv2.countNonZero(img)) == 0:
            break

    return skel


def _skeleton_arc_length_px(skel_u8: np.ndarray) -> float:
    """Estimate geodesic pixel arc-length along an 8-connected binary skeleton."""
    pts = (skel_u8 > 0).astype(np.float32)
    n_px = float(pts.sum())
    if n_px <= 1.0:
        return n_px

    # Count 4-connected orthogonal links (weight 1.0) and diagonal links (weight sqrt(2))
    horiz = float((pts[:, :-1] * pts[:, 1:]).sum())
    vert = float((pts[:-1, :] * pts[1:, :]).sum())
    diag1 = float((pts[:-1, :-1] * pts[1:, 1:]).sum())
    diag2 = float((pts[:-1, 1:] * pts[1:, :-1]).sum())

    arc_len = horiz + vert + math.sqrt(2.0) * (diag1 + diag2)
    # Isolated pixels or dense junctions fallback safely to at least n_px if no edges
    return max(arc_len, n_px * 0.85)


def analyze_cracks(
    crack_mask: np.ndarray,
    pixels_per_cm: float = 10.0,
) -> Dict[str, Any]:
    """
    Analyze Class 1 crack mask via skeletonization and Euclidean distance transform.
    Returns cumulative length (px, cm, m) and mean/max crack aperture width (px, mm).
    """
    bin_u8 = (crack_mask > 0).astype(np.uint8)
    area_px = int(np.count_nonzero(bin_u8))
    if area_px == 0:
        return {
            "crack_area_px": 0,
            "crack_skeleton_px": 0,
            "crack_length_px": 0.0,
            "crack_length_cm": 0.0,
            "crack_length_m": 0.0,
            "mean_width_px": 0.0,
            "max_width_px": 0.0,
            "mean_width_mm": 0.0,
            "skeleton_mask": np.zeros_like(bin_u8, dtype=np.uint8),
        }

    skel = skeletonize_mask(bin_u8)
    skel_px = int(np.count_nonzero(skel))
    length_px = _skeleton_arc_length_px(skel)

    # Distance transform gives half-width from center to nearest boundary
    dist = cv2.distanceTransform(bin_u8, cv2.DIST_L2, 5)
    if skel_px > 0:
        radii = dist[skel > 0]
    else:
        radii = dist[bin_u8 > 0]

    widths_px = 2.0 * radii
    mean_width_px = float(np.mean(widths_px)) if widths_px.size > 0 else 0.0
    max_width_px = float(np.max(widths_px)) if widths_px.size > 0 else 0.0

    px_per_cm = max(1e-6, float(pixels_per_cm))
    length_cm = length_px / px_per_cm
    mean_width_mm = (mean_width_px / px_per_cm) * 10.0

    return {
        "crack_area_px": area_px,
        "crack_skeleton_px": skel_px,
        "crack_length_px": round(length_px, 2),
        "crack_length_cm": round(length_cm, 2),
        "crack_length_m": round(length_cm / 100.0, 4),
        "mean_width_px": round(mean_width_px, 2),
        "max_width_px": round(max_width_px, 2),
        "mean_width_mm": round(mean_width_mm, 2),
        "skeleton_mask": skel,
    }


def analyze_alligator(
    alligator_mask: np.ndarray,
    pixels_per_cm: float = 10.0,
) -> Dict[str, Any]:
    """Extract surface area and patch count for Class 2 Alligator / Fatigue Cracking."""
    bin_u8 = (alligator_mask > 0).astype(np.uint8)
    area_px = int(np.count_nonzero(bin_u8))
    if area_px == 0:
        return {
            "alligator_patch_count": 0,
            "alligator_area_px": 0,
            "alligator_area_cm2": 0.0,
            "alligator_area_m2": 0.0,
        }

    num_labels, _ = cv2.connectedComponents(bin_u8)
    px_per_cm = max(1e-6, float(pixels_per_cm))
    area_cm2 = area_px / (px_per_cm ** 2)
    return {
        "alligator_patch_count": max(0, int(num_labels - 1)),
        "alligator_area_px": area_px,
        "alligator_area_cm2": round(area_cm2, 2),
        "alligator_area_m2": round(area_cm2 / 10000.0, 6),
    }


def analyze_potholes(
    pothole_mask: np.ndarray,
    pixels_per_cm: float = 10.0,
    min_area_px: int = 25,
) -> Dict[str, Any]:
    """
    Extract contour geometry for Class 3 Potholes:
      - Bounding box [x, y, w, h]
      - Pixel & metric area
      - Convex hull area & convex hull deficit = (hull_area - area) / hull_area
      - Equivalent circular diameter = sqrt(4 * area / pi)
    """
    bin_u8 = (pothole_mask > 0).astype(np.uint8) * 255
    contours, _ = cv2.findContours(bin_u8, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    px_per_cm = max(1e-6, float(pixels_per_cm))

    potholes: List[Dict[str, Any]] = []
    total_area_px = 0.0

    for cnt in contours:
        area_px = float(cv2.contourArea(cnt))
        if area_px < float(min_area_px):
            continue
        x, y, w, h = cv2.boundingRect(cnt)
        hull = cv2.convexHull(cnt)
        hull_area_px = max(area_px, float(cv2.contourArea(hull)))
        hull_deficit = max(0.0, (hull_area_px - area_px) / max(1e-6, hull_area_px))
        eq_diameter_px = math.sqrt((4.0 * area_px) / math.pi)

        area_cm2 = area_px / (px_per_cm ** 2)
        total_area_px += area_px
        potholes.append(
            {
                "bbox_xywh": [int(x), int(y), int(w), int(h)],
                "area_px": round(area_px, 2),
                "area_cm2": round(area_cm2, 2),
                "hull_area_px": round(hull_area_px, 2),
                "convex_hull_deficit": round(hull_deficit, 4),
                "equivalent_diameter_px": round(eq_diameter_px, 2),
                "equivalent_diameter_cm": round(eq_diameter_px / px_per_cm, 2),
            }
        )

    total_area_cm2 = total_area_px / (px_per_cm ** 2)
    return {
        "pothole_count": len(potholes),
        "pothole_total_area_px": round(total_area_px, 2),
        "pothole_total_area_cm2": round(total_area_cm2, 2),
        "pothole_total_area_m2": round(total_area_cm2 / 10000.0, 6),
        "potholes": potholes,
    }


def compute_pavement_distress_index(
    crack_length_m: float,
    alligator_area_m2: float,
    pothole_area_m2: float,
    inspected_area_m2: float,
    alpha: float = 8.0,
    beta: float = 180.0,
    gamma: float = 350.0,
) -> Dict[str, Any]:
    """
    Compute empirical Pavement Distress Index per square meter:
      Deduct Value = alpha * (Crack Length / Area)
                   + beta  * (Alligator Area / Area)
                   + gamma * (Pothole Area / Area)
    """
    area_m2 = max(1e-6, float(inspected_area_m2))
    crack_density_m_per_m2 = float(crack_length_m) / area_m2
    alligator_ratio = float(alligator_area_m2) / area_m2
    pothole_ratio = float(pothole_area_m2) / area_m2

    deduct_value = (
        float(alpha) * crack_density_m_per_m2
        + float(beta) * alligator_ratio
        + float(gamma) * pothole_ratio
    )
    deduct_clamped = float(np.clip(deduct_value, 0.0, 100.0))
    pci_estimate = float(np.clip(100.0 - deduct_clamped, 0.0, 100.0))

    if pci_estimate >= 70.0:
        condition = "Good"
    elif pci_estimate >= 45.0:
        condition = "Fair"
    else:
        condition = "Poor"

    return {
        "deduct_value": round(deduct_value, 2),
        "deduct_value_clamped": round(deduct_clamped, 2),
        "pci_estimate": round(pci_estimate, 2),
        "road_condition": condition,
        "inspected_area_m2": round(area_m2, 4),
        "weights": {"alpha": alpha, "beta": beta, "gamma": gamma},
    }


def analyze_mask_severity(
    class_mask: np.ndarray,
    pixels_per_cm: float = 10.0,
    min_pothole_area_px: int = 25,
    alpha: float = 8.0,
    beta: float = 180.0,
    gamma: float = 350.0,
    include_skeleton_mask: bool = False,
) -> Dict[str, Any]:
    """
    End-to-end geometric severity analysis on a 2D integer mask (H, W) with IDs {0, 1, 2, 3}.
    """
    h, w = class_mask.shape[:2]
    px_per_cm = max(1e-6, float(pixels_per_cm))
    inspected_area_m2 = (h * w) / ((px_per_cm * 100.0) ** 2)

    crack_info = analyze_cracks((class_mask == 1).astype(np.uint8), pixels_per_cm=px_per_cm)
    alligator_info = analyze_alligator((class_mask == 2).astype(np.uint8), pixels_per_cm=px_per_cm)
    pothole_info = analyze_potholes(
        (class_mask == 3).astype(np.uint8),
        pixels_per_cm=px_per_cm,
        min_area_px=min_pothole_area_px,
    )

    pdi = compute_pavement_distress_index(
        crack_length_m=crack_info["crack_length_m"],
        alligator_area_m2=alligator_info["alligator_area_m2"],
        pothole_area_m2=pothole_info["pothole_total_area_m2"],
        inspected_area_m2=inspected_area_m2,
        alpha=alpha,
        beta=beta,
        gamma=gamma,
    )

    if not include_skeleton_mask:
        crack_info = {k: v for k, v in crack_info.items() if k != "skeleton_mask"}

    return {
        "image_shape": [int(h), int(w)],
        "pixels_per_cm": px_per_cm,
        "cracks": crack_info,
        "alligator": alligator_info,
        "potholes": pothole_info,
        "pavement_distress_index": pdi,
    }


def render_telemetry_overlay(
    bgr_frame: np.ndarray,
    class_mask: np.ndarray,
    severity_report: Dict[str, Any],
    frame_idx: Optional[int] = None,
    alpha_blend: float = 0.45,
) -> np.ndarray:
    """
    Overlay color-coded segmentation masks, legend, and dynamic telemetry HUD onto a BGR frame.
    """
    canvas = bgr_frame.copy()
    h, w = canvas.shape[:2]
    if class_mask.shape[:2] != (h, w):
        mask_resized = cv2.resize(class_mask.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST)
    else:
        mask_resized = class_mask.astype(np.uint8)

    color_overlay = np.zeros_like(canvas, dtype=np.uint8)
    fg = mask_resized > 0
    for cid, bgr_color in CLASS_COLORS_BGR.items():
        if cid == 0:
            continue
        color_overlay[mask_resized == cid] = bgr_color

    if np.any(fg):
        blended = cv2.addWeighted(canvas, 1.0 - alpha_blend, color_overlay, alpha_blend, 0.0)
        canvas[fg] = blended[fg]

    # Draw bounding boxes for detected potholes
    for ph in severity_report.get("potholes", {}).get("potholes", []):
        x, y, bw, bh = ph["bbox_xywh"]
        cv2.rectangle(canvas, (x, y), (x + bw, y + bh), CLASS_COLORS_BGR[3], 2)

    # Dynamic Telemetry HUD (top-left)
    cracks = severity_report.get("cracks", {})
    potholes = severity_report.get("potholes", {})
    pdi = severity_report.get("pavement_distress_index", {})

    cond = pdi.get("road_condition", "Good")
    cond_color = (80, 220, 80) if cond == "Good" else ((0, 200, 255) if cond == "Fair" else (60, 60, 240))

    hud_lines = [
        f"Road Condition: {cond} (Deduct: {pdi.get('deduct_value', 0.0):.1f})",
        f"Crack Length: {cracks.get('crack_length_cm', 0.0):.1f} cm | Width: {cracks.get('mean_width_mm', 0.0):.1f} mm",
        f"Pothole Count: {potholes.get('pothole_count', 0)} | Alligator: {severity_report.get('alligator', {}).get('alligator_area_cm2', 0.0):.1f} cm2",
    ]
    if frame_idx is not None:
        hud_lines.insert(0, f"Frame #{frame_idx} (Single-Pass)")

    panel_w = min(w - 16, 470)
    panel_h = 22 + 22 * len(hud_lines)
    cv2.rectangle(canvas, (8, 8), (8 + panel_w, 8 + panel_h), (20, 20, 24), -1)
    cv2.rectangle(canvas, (8, 8), (8 + panel_w, 8 + panel_h), cond_color, 1)

    for i, text in enumerate(hud_lines):
        color = cond_color if "Road Condition:" in text else (240, 240, 240)
        cv2.putText(canvas, text, (16, 28 + i * 22), cv2.FONT_HERSHEY_SIMPLEX, 0.52, color, 1, cv2.LINE_AA)

    # Legend (top-right if wide enough, else bottom-left)
    legend_items = [(1, "Cracks"), (2, "Alligator"), (3, "Pothole")]
    lx = max(8, w - 165) if w >= 640 else 8
    ly = 8 if w >= 640 else (16 + panel_h)
    cv2.rectangle(canvas, (lx, ly), (lx + 155, ly + 82), (20, 20, 24), -1)
    for idx, (cid, label) in enumerate(legend_items):
        cy = ly + 18 + idx * 24
        cv2.rectangle(canvas, (lx + 10, cy - 10), (lx + 26, cy + 4), CLASS_COLORS_BGR[cid], -1)
        cv2.putText(canvas, label, (lx + 34, cy + 2), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (235, 235, 235), 1, cv2.LINE_AA)

    return canvas
