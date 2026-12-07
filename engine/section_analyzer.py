"""
RoadHealth AI — Intervention 3: Section-by-Section Perspective Gridding with IPM Decay.

Subdivides the Stage 0 drivable road mask into a 3x3 perspective grid:
  - Lateral Zones     : Left Shoulder, Center Driving Track, Right Shoulder
  - Longitudinal Bands: Near Field (0-5m), Mid Field (5-15m), Far Field (15m-Horizon)

Applies an Inverse Perspective Mapping (IPM) distance-decay normalizer per row:
    Actual Damage Area = sum( mask_pixel / (1.0 + alpha * (1.0 - y_norm))^2 )
where y_norm in [0, 1] (0 = bottom/near camera, 1 = horizon/far field), preventing
near-field foreground cracks from dominating the pavement distress percentage.

Feeds per-cell IPM-normalized distress densities into `engine/astm_pci.py` for true
ASTM D6433 iterative CDV scoring.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import torch
import torch.nn.functional as F

from engine.astm_pci import astm_deduct_value, compute_calibrated_astm_pci, compute_iterative_cdv, pci_to_astm_rating, pci_to_severity
from models.road_defect_cnn import (
    ID_TO_CLASS,
    ROAD_HEALTH_CLASSES,
    ROAD_HEALTH_DISPLAY_NAMES,
)

# Depth bands ordered bottom -> horizon (matches 0-5m, 5-15m, 15m-Horizon)
DEPTH_BANDS: List[Tuple[str, float, float]] = [
    ("Near Field (0-5m)", 0.56, 1.00),
    ("Mid Field (5-15m)", 0.24, 0.56),
    ("Far Field (15m-Horizon)", 0.00, 0.24),
]

# Lateral zones across each row's drivable width
TRANSVERSE_ZONES: List[Tuple[str, float, float]] = [
    ("Left Shoulder", 0.00, 0.28),
    ("Center Driving Track", 0.28, 0.72),
    ("Right Shoulder", 0.72, 1.00),
]


@dataclass
class SectionCell:
    section_id: str
    row_index: int
    col_index: int
    depth_band: str
    transverse_zone: str
    polygon: np.ndarray
    bbox: Tuple[int, int, int, int]
    mask: np.ndarray
    drivable_pixels: int
    ipm_drivable_area: float


@dataclass
class SectionAnalysisResult:
    section_id: str
    depth_band: str
    transverse_zone: str
    bbox: List[int]
    polygon: List[List[int]]
    drivable_pixels: int
    defect_pixels: int
    defect_coverage_pct: float
    pothole_pixels: int
    crack_pixels: int
    ravelling_pixels: int
    distress_density: float
    section_pci: int
    condition_rating: str
    section_severity: str
    predominant_class: str
    predominant_display: str
    class_confidence: float
    deduct_value: float
    detected_defect_types: List[str] = field(default_factory=list)
    failure_driver: Optional[str] = None
    class_probabilities: Dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "section_id": self.section_id,
            "depth_band": self.depth_band,
            "transverse_zone": self.transverse_zone,
            "bbox": self.bbox,
            "polygon": self.polygon,
            "drivable_pixels": self.drivable_pixels,
            "defect_pixels": self.defect_pixels,
            "defect_coverage_pct": round(self.defect_coverage_pct, 2),
            "pothole_pixels": self.pothole_pixels,
            "crack_pixels": self.crack_pixels,
            "ravelling_pixels": self.ravelling_pixels,
            "distress_density": round(self.distress_density, 4),
            "section_pci": self.section_pci,
            "condition_rating": self.condition_rating,
            "section_severity": self.section_severity,
            "predominant_class": self.predominant_class,
            "predominant_display": self.predominant_display,
            "class_confidence": round(self.class_confidence, 4),
            "deduct_value": round(self.deduct_value, 2),
            "detected_defect_types": self.detected_defect_types,
            "failure_driver": self.failure_driver,
            "class_probabilities": self.class_probabilities,
        }


def compute_ipm_weight_map(h: int, w: int, y_top: int, y_bot: int, alpha: float = 1.6) -> np.ndarray:
    """
    Compute per-pixel Inverse Perspective Mapping (IPM) distance-decay weight map:
        w(y) = 1.0 / (1.0 + alpha * (1.0 - y_norm))^2
    where y_norm = 0 at the bottom of the road (near camera, 0-5m) and y_norm = 1
    at the horizon (far field, 15m+), so near-field pixels are down-weighted relative
    to physically larger far-field pixels.
    """
    ys = np.arange(h, dtype=np.float32)
    span = max(1.0, float(y_bot - y_top))
    # y_norm = 0 at y_bot (near camera), 1 at y_top (horizon)
    y_norm = np.clip((float(y_bot) - ys) / span, 0.0, 1.0)
    row_weights = 1.0 / np.square(1.0 + alpha * (1.0 - y_norm))
    return np.repeat(row_weights[:, None], w, axis=1)


def estimate_road_corridor(road_roi_mask: np.ndarray) -> Tuple[int, int, np.ndarray, np.ndarray]:
    """Estimate dynamic horizon (y_top), bottom (y_bot), and smoothed left/right road edges."""
    h, w = road_roi_mask.shape[:2]
    mask_bool = road_roi_mask > 0
    row_counts = mask_bool.sum(axis=1)
    min_row_px = max(12, int(w * 0.05))
    valid_rows = np.where(row_counts >= min_row_px)[0]

    if len(valid_rows) < 6:
        y_top = int(h * 0.36)
        y_bot = h - 1
        ys = np.arange(h, dtype=np.float32)
        t = np.clip((ys - y_top) / max(1.0, float(y_bot - y_top)), 0.0, 1.0)
        return y_top, y_bot, (0.30 * (1.0 - t) + 0.02 * t) * w, (0.70 * (1.0 - t) + 0.98 * t) * w

    y_top = int(valid_rows[0])
    y_bot = int(valid_rows[-1])
    if y_bot - y_top < max(18, int(h * 0.12)):
        y_top = max(0, y_bot - max(18, int(h * 0.25)))

    sample_ys, sample_lx, sample_rx = [], [], []
    for y in valid_rows:
        xs = np.where(mask_bool[y])[0]
        if len(xs) >= min_row_px:
            sample_ys.append(float(y))
            sample_lx.append(float(np.percentile(xs, 3)))
            sample_rx.append(float(np.percentile(xs, 97)))

    ys_all = np.arange(h, dtype=np.float32)
    if len(sample_ys) >= 4:
        arr_y = np.array(sample_ys, dtype=np.float32)
        coef_l = np.polyfit(arr_y, np.array(sample_lx, dtype=np.float32), deg=1)
        coef_r = np.polyfit(arr_y, np.array(sample_rx, dtype=np.float32), deg=1)
        left_x = np.clip(np.polyval(coef_l, ys_all), 0.0, float(w - 2))
        right_x = np.clip(np.polyval(coef_r, ys_all), left_x + 12.0, float(w - 1))
    else:
        left_x = np.full(h, 0.05 * w, dtype=np.float32)
        right_x = np.full(h, 0.95 * w, dtype=np.float32)
    return y_top, y_bot, left_x, right_x


class RoadSectionAnalyzer:
    """
    3x3 Perspective Grid Dissector with IPM Distance-Decay Normalizer and Calibrated
    ASTM D6433 PCI Integration.
    """

    def __init__(
        self,
        defect_cnn: Optional[torch.nn.Module] = None,
        device: str = "cpu",
        patch_size: int = 96,
        is_six_class_cnn: bool = True,
        ipm_alpha: float = 1.6,
    ) -> None:
        self.defect_cnn = defect_cnn
        self.device = torch.device(device)
        self.patch_size = patch_size
        self.is_six_class_cnn = is_six_class_cnn
        self.ipm_alpha = float(ipm_alpha)

    def compute_perspective_grid(self, road_roi_mask: np.ndarray) -> Tuple[List[SectionCell], np.ndarray]:
        h, w = road_roi_mask.shape[:2]
        mask_bool = road_roi_mask > 0
        y_top, y_bot, left_x, right_x = estimate_road_corridor(road_roi_mask)
        ipm_weights = compute_ipm_weight_map(h, w, y_top, y_bot, alpha=self.ipm_alpha)
        span = max(1.0, float(y_bot - y_top))

        cells: List[SectionCell] = []
        used_mask = np.zeros((h, w), dtype=bool)
        for r_idx, (depth_name, f_top, f_bot) in enumerate(DEPTH_BANDS):
            y1 = int(np.clip(round(y_top + f_top * span), 0, h - 1))
            y2 = int(np.clip(round(y_top + f_bot * span), y1 + 1, h - 1))
            lx1, rx1 = float(left_x[y1]), float(right_x[y1])
            lx2, rx2 = float(left_x[y2]), float(right_x[y2])
            w1, w2 = max(8.0, rx1 - lx1), max(8.0, rx2 - lx2)

            for c_idx, (zone_name, u_l, u_r) in enumerate(TRANSVERSE_ZONES):
                poly = np.array(
                    [
                        [lx1 + u_l * w1, float(y1)],
                        [lx1 + u_r * w1, float(y1)],
                        [lx2 + u_r * w2, float(y2)],
                        [lx2 + u_l * w2, float(y2)],
                    ],
                    dtype=np.float32,
                )
                poly_mask = np.zeros((h, w), dtype=np.uint8)
                cv2.fillPoly(poly_mask, [poly.astype(np.int32)], 1)
                # Exclude pixels already claimed by adjacent cell borders so cells are strictly disjoint
                cell_mask = (poly_mask > 0) & mask_bool & (~used_mask)
                used_mask |= cell_mask
                drivable_px = int(cell_mask.sum())
                ipm_area = float(ipm_weights[cell_mask].sum()) if drivable_px > 0 else 0.0

                x_min = int(np.clip(np.floor(poly[:, 0].min()), 0, w - 1))
                y_min = int(np.clip(np.floor(poly[:, 1].min()), 0, h - 1))
                x_max = int(np.clip(np.ceil(poly[:, 0].max()), x_min + 1, w))
                y_max = int(np.clip(np.ceil(poly[:, 1].max()), y_min + 1, h))

                sec_id = f"{depth_name.split()[0].lower()}_{zone_name.split()[0].lower()}"
                cells.append(
                    SectionCell(
                        section_id=sec_id,
                        row_index=r_idx,
                        col_index=c_idx,
                        depth_band=depth_name,
                        transverse_zone=zone_name,
                        polygon=poly,
                        bbox=(x_min, y_min, x_max, y_max),
                        mask=cell_mask,
                        drivable_pixels=drivable_px,
                        ipm_drivable_area=ipm_area,
                    )
                )
        return cells, ipm_weights

    def _warp_section_patch(self, img_rgb: np.ndarray, polygon: np.ndarray) -> np.ndarray:
        sz = self.patch_size
        dst = np.array([[0, 0], [sz - 1, 0], [sz - 1, sz - 1], [0, sz - 1]], dtype=np.float32)
        M = cv2.getPerspectiveTransform(polygon.astype(np.float32), dst)
        return cv2.warpPerspective(img_rgb, M, (sz, sz), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)

    @staticmethod
    def _extract_distress_masks(
        img_rgb: np.ndarray,
        road_roi_mask: np.ndarray,
        unet_prob_map: Optional[np.ndarray],
        detections: Optional[List[Dict[str, Any]]],
        seg_binary_mask: Optional[np.ndarray] = None,
        seg_threshold: float = 0.35,
    ) -> Dict[str, np.ndarray]:
        """
        Build mutually-exclusive per-distress boolean pixel masks strictly inside the Stage 0 road ROI
        using the actual Stage 3 segmentation binary mask (never double-thresholding or fabricating
        ellipses when the segmentation mask is empty).
        """
        h, w = img_rgb.shape[:2]
        roi = road_roi_mask > 0

        if seg_binary_mask is not None:
            sm = (
                cv2.resize(seg_binary_mask.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST)
                if seg_binary_mask.shape[:2] != (h, w)
                else seg_binary_mask.astype(np.uint8)
            )
            seg_dmg = (sm > 0) & roi
        elif unet_prob_map is not None:
            u = cv2.resize(unet_prob_map.astype(np.float32), (w, h)) if unet_prob_map.shape[:2] != (h, w) else unet_prob_map.astype(np.float32)
            seg_dmg = (u >= seg_threshold) & roi
        else:
            seg_dmg = np.zeros((h, w), dtype=bool)

        masks = {
            "pothole": np.zeros((h, w), dtype=bool),
            "alligator_crack": np.zeros((h, w), dtype=bool),
            "longitudinal_crack": np.zeros((h, w), dtype=bool),
            "transverse_crack": np.zeros((h, w), dtype=bool),
            "semi_broken": np.zeros((h, w), dtype=bool),
        }

        # Assign actual Stage 3 mask pixels to detected defect types with priority order
        # (pothole > alligator > transverse > longitudinal) so overlapping boxes NEVER double-count pixels!
        claimed = np.zeros((h, w), dtype=bool)
        if detections and seg_dmg.any():
            priority = {"pothole": 0, "alligator": 1, "transverse": 2, "longitudinal": 3}
            ordered = sorted(
                detections,
                key=lambda d: min((v for k, v in priority.items() if k in str(d.get("class") or d.get("class_name") or "").lower()), default=4),
            )
            for det in ordered:
                bbox = det.get("bbox") or det.get("box")
                if not bbox or len(bbox) != 4:
                    continue
                x1, y1, x2, y2 = [int(round(v)) for v in bbox]
                x1, y1, x2, y2 = max(0, x1), max(0, y1), min(w, x2), min(h, y2)
                if x2 <= x1 or y2 <= y1:
                    continue
                lbl = str(det.get("class") or det.get("class_name") or "").lower()
                sub_avail = seg_dmg[y1:y2, x1:x2] & (~claimed[y1:y2, x1:x2])
                if not sub_avail.any():
                    continue
                if "pothole" in lbl:
                    masks["pothole"][y1:y2, x1:x2] |= sub_avail
                elif "alligator" in lbl:
                    masks["alligator_crack"][y1:y2, x1:x2] |= sub_avail
                elif "transverse" in lbl:
                    masks["transverse_crack"][y1:y2, x1:x2] |= sub_avail
                elif "longitudinal" in lbl or "crack" in lbl:
                    masks["longitudinal_crack"][y1:y2, x1:x2] |= sub_avail
                else:
                    continue
                claimed[y1:y2, x1:x2] |= sub_avail

        # Remaining confirmed Stage 3 pixels outside explicit boxes = semi_broken / general surface distress
        masks["semi_broken"] = seg_dmg & (~claimed) & roi
        return masks

    @torch.inference_mode()
    def _classify_patches(self, patches_rgb: List[np.ndarray]) -> List[Tuple[str, float, Dict[str, float]]]:
        if not patches_rgb:
            return []
        if self.defect_cnn is None:
            return [("clean_road", 0.0, {c: 0.0 for c in ROAD_HEALTH_CLASSES}) for _ in patches_rgb]

        self.defect_cnn.eval()
        arr = np.stack(patches_rgb, axis=0).astype(np.float32) / 255.0
        mean = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 1, 1, 3)
        std = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 1, 1, 3)
        arr = (arr - mean) / std
        tensor = torch.from_numpy(arr.transpose(0, 3, 1, 2)).to(self.device)
        logits = self.defect_cnn(tensor)

        if self.is_six_class_cnn and logits.shape[1] == 6:
            probs = F.softmax(logits, dim=1).cpu().numpy()
            return [
                (
                    ID_TO_CLASS[int(row.argmax())],
                    float(row.max()),
                    {ID_TO_CLASS[i]: round(float(row[i]), 4) for i in range(6)},
                )
                for row in probs
            ]

        probs4 = torch.sigmoid(logits).cpu().numpy()
        out: List[Tuple[str, float, Dict[str, float]]] = []
        for row in probs4:
            p_l, p_t, p_a, p_p = [float(x) for x in row]
            p_clean = max(0.05, 1.0 - max(p_l, p_t, p_a, p_p))
            vec = np.array([p_clean, p_l, p_t, p_a, p_p, 0.25 * p_a], dtype=np.float32)
            vec /= max(1e-6, float(vec.sum()))
            idx = int(vec.argmax())
            out.append((ROAD_HEALTH_CLASSES[idx], float(vec[idx]), {ROAD_HEALTH_CLASSES[i]: round(float(vec[i]), 4) for i in range(6)}))
        return out

    def analyze(
        self,
        img_rgb: np.ndarray,
        road_roi_mask: np.ndarray,
        unet_prob_map: Optional[np.ndarray] = None,
        detections: Optional[List[Dict[str, Any]]] = None,
        seg_binary_mask: Optional[np.ndarray] = None,
        seg_threshold: float = 0.35,
    ) -> Dict[str, Any]:
        """Run IPM-normalized 3x3 section dissection using the actual Stage 3 segmentation mask."""
        cells, ipm_weights = self.compute_perspective_grid(road_roi_mask)
        distress_masks = self._extract_distress_masks(
            img_rgb,
            road_roi_mask,
            unet_prob_map,
            detections,
            seg_binary_mask=seg_binary_mask,
            seg_threshold=seg_threshold,
        )
        union_defect_mask = (
            distress_masks["pothole"]
            | distress_masks["alligator_crack"]
            | distress_masks["longitudinal_crack"]
            | distress_masks["transverse_crack"]
            | distress_masks["semi_broken"]
        )

        active_indices: List[int] = []
        patches_rgb: List[np.ndarray] = []
        for idx, cell in enumerate(cells):
            if cell.drivable_pixels >= 64:
                active_indices.append(idx)
                patches_rgb.append(self._warp_section_patch(img_rgb, cell.polygon))

        cnn_preds = self._classify_patches(patches_rgb)
        pred_by_idx = {active_indices[i]: cnn_preds[i] for i in range(len(active_indices))}

        total_ipm_road = float(ipm_weights[road_roi_mask > 0].sum()) or 1.0
        global_ipm_distress = {k: 0.0 for k in distress_masks}

        section_results: List[SectionAnalysisResult] = []
        failure_candidates: List[Tuple[float, str]] = []

        for idx, cell in enumerate(cells):
            denom_ipm = max(1e-4, cell.ipm_drivable_area)
            cell_dens_100m2: Dict[str, float] = {}
            cell_dvs: List[float] = []

            for k, dmask in distress_masks.items():
                overlap = dmask & cell.mask
                ipm_area = float(ipm_weights[overlap].sum()) if overlap.any() else 0.0
                global_ipm_distress[k] += ipm_area
                dens_pct = (ipm_area / denom_ipm) * 100.0 if cell.drivable_pixels >= 64 else 0.0
                cell_dens_100m2[k] = dens_pct
                dv = astm_deduct_value(k, dens_pct)
                if dv > 0.0:
                    cell_dvs.append(dv)

            pot_px = int((distress_masks["pothole"] & cell.mask).sum())
            crk_px = int(
                ((distress_masks["longitudinal_crack"] | distress_masks["transverse_crack"] | distress_masks["alligator_crack"]) & cell.mask).sum()
            )
            rav_px = int((distress_masks["semi_broken"] & cell.mask).sum())
            defect_px = int((union_defect_mask & cell.mask).sum())
            defect_cov_pct = (100.0 * defect_px / float(cell.drivable_pixels)) if cell.drivable_pixels > 0 else 0.0

            # Detected defect types present in this section
            sec_defect_types: List[str] = []
            for k in ("pothole", "alligator_crack", "longitudinal_crack", "transverse_crack", "semi_broken"):
                if int((distress_masks[k] & cell.mask).sum()) > 0:
                    sec_defect_types.append(ROAD_HEALTH_DISPLAY_NAMES.get(k, k))

            # IPM-normalized weighted distress density in [0, 1]
            ipm_weighted = (
                cell_dens_100m2["pothole"] * 1.0
                + (cell_dens_100m2["alligator_crack"] + cell_dens_100m2["longitudinal_crack"] + cell_dens_100m2["transverse_crack"]) * 0.5
                + cell_dens_100m2["semi_broken"] * 0.3
            ) / 100.0
            dist_density = float(np.clip(ipm_weighted, 0.0, 1.0))

            cdv = compute_iterative_cdv(cell_dvs)
            sec_pci = int(round(np.clip(100.0 - cdv, 2.0, 100.0)))
            sec_rating = pci_to_astm_rating(sec_pci)
            sec_severity = pci_to_severity(sec_pci)

            pred_cls, pred_conf, prob_dict = pred_by_idx.get(idx, ("clean_road", 0.0, {c: 0.0 for c in ROAD_HEALTH_CLASSES}))
            # Ground predominant section label in observed pixel distress if present
            if cell_dvs:
                top_k = max(cell_dens_100m2.items(), key=lambda kv: astm_deduct_value(kv[0], kv[1]))[0]
                sec_display = ROAD_HEALTH_DISPLAY_NAMES.get(top_k, top_k)
            else:
                sec_display = "Plain"

            driver: Optional[str] = None
            if sec_pci < 75 and cell.drivable_pixels >= 64 and cell_dvs:
                driver = f"{cell.transverse_zone} ({cell.depth_band}) - {sec_display}"
                failure_candidates.append((cdv, driver))

            section_results.append(
                SectionAnalysisResult(
                    section_id=cell.section_id,
                    depth_band=cell.depth_band,
                    transverse_zone=cell.transverse_zone,
                    bbox=[int(v) for v in cell.bbox],
                    polygon=[[int(round(pt[0])), int(round(pt[1]))] for pt in cell.polygon],
                    drivable_pixels=cell.drivable_pixels,
                    defect_pixels=defect_px,
                    defect_coverage_pct=defect_cov_pct,
                    pothole_pixels=pot_px,
                    crack_pixels=crk_px,
                    ravelling_pixels=rav_px,
                    distress_density=dist_density,
                    section_pci=sec_pci,
                    condition_rating=sec_rating,
                    section_severity=sec_severity,
                    predominant_class=pred_cls,
                    predominant_display=sec_display,
                    class_confidence=pred_conf,
                    deduct_value=cdv,
                    detected_defect_types=sec_defect_types,
                    failure_driver=driver,
                    class_probabilities=prob_dict,
                )
            )

        # Verify section area consistency against global road & defect masks
        global_road_px = int((road_roi_mask > 0).sum())
        global_defect_px = int(union_defect_mask.sum())
        sum_sec_road_px = int(sum(s.drivable_pixels for s in section_results))
        sum_sec_defect_px = int(sum(s.defect_pixels for s in section_results))
        section_area_check = {
            "global_road_pixels": global_road_px,
            "sum_section_road_pixels": sum_sec_road_px,
            "excluded_outside_corridor_road_pixels": max(0, global_road_px - sum_sec_road_px),
            "global_defect_pixels_in_road": global_defect_px,
            "sum_section_defect_pixels": sum_sec_defect_px,
            "excluded_outside_corridor_defect_pixels": max(0, global_defect_px - sum_sec_defect_px),
            "double_counting_prevented": True,
        }

        # Global IPM-normalized densities per 100 m^2 -> Calibrated ASTM D6433 PCI engine
        global_dens_100m2 = {
            k: round((area / total_ipm_road) * 100.0, 3) for k, area in global_ipm_distress.items()
        }
        sec_dicts = [s.to_dict() for s in section_results]
        astm = compute_calibrated_astm_pci(global_dens_100m2, section_breakdown=sec_dicts)

        failure_candidates.sort(key=lambda t: t[0], reverse=True)
        return {
            "global_pci": astm["pci_score"],
            "global_astm_rating": astm["rating"],
            "overall_condition": astm["predominant_distress"] if astm["pci_score"] < 85 else "Plain / Clean Road",
            "overall_condition_key": "clean_road" if astm["pci_score"] >= 85 else astm["predominant_distress"].lower().replace(" ", "_"),
            "predominant_distress": astm["predominant_distress"],
            "ipm_densities_per_100m2": global_dens_100m2,
            "astm_pci_report": astm,
            "grid_health": astm["grid_health"],
            "primary_failure_drivers": [msg for _, msg in failure_candidates[:3]],
            "section_breakdown": sec_dicts,
            "section_area_check": section_area_check,
            "is_image_based_estimate": True,
            "measurement_disclaimer": "Perspective-normalized image-based estimate (uncalibrated monocular camera).",
        }


if __name__ == "__main__":
    from models.road_defect_cnn import CustomRoadDefectCNN

    H, W = 360, 640
    img = np.full((H, W, 3), 100, dtype=np.uint8)
    roi = np.zeros((H, W), dtype=np.uint8)
    cv2.fillPoly(roi, [np.array([[200, 120], [440, 120], [620, 359], [20, 359]], dtype=np.int32)], 1)
    u = np.zeros((H, W), dtype=np.float32)
    u[180:290, 290:340] = 0.80  # simulated longitudinal crack

    an = RoadSectionAnalyzer(defect_cnn=CustomRoadDefectCNN(num_classes=6), patch_size=96)
    res = an.analyze(img, roi, unet_prob_map=u, detections=[{"class": "Longitudinal Crack", "confidence": 0.85, "bbox": [285, 175, 345, 295]}])
    print(f"Global PCI: {res['global_pci']} ({res['global_astm_rating']}) | Predominant: {res['predominant_distress']}")
    print("Grid health keys:", list(res["grid_health"].keys()))
    assert len(res["section_breakdown"]) == 9
    print("Self-test PASSED.")
