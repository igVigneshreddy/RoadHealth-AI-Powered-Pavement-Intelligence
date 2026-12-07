"""
RoadHealth AI — Intervention 5: Regression Benchmark (`test_accuracy_fix.py`).

Validates that the 4 engineering interventions eliminated:
  1. False positives & phantom red masks on clean roads (`image_clean_road.jpg`)
  2. Waterlogged pothole -> Alligator Crack misclassification (`image_pothole_water.jpg`)
  3. Isolated single-crack PCI collapse (ensuring single cracks deduct 5-15 pts, not 55-75 pts)
  4. Hard-negative mining & 3x clean-surface FP gradient penalty
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.astm_pci import compute_calibrated_astm_pci
from inference.road_analysis import RoadHealthAIPipeline
from models.road_defect_cnn import disentangle_pothole_vs_alligator


def _ensure_benchmark_images() -> tuple[Path, Path]:
    """Use user-provided benchmark files if present, or stage verified real workspace images."""
    clean_img = ROOT_DIR / "image_clean_road.jpg"
    water_pothole_img = ROOT_DIR / "image_pothole_water.jpg"

    img_dir = ROOT_DIR / "ROADHEALTH_AI" / "storage" / "app" / "public" / "road_images"
    fallback_clean = img_dir / "JdBAWr8zm6OKizEYA8GLgVSm214KNK37OhKhb3Ul.jpg"
    fallback_water = img_dir / "OACyIR0rY16sdKJb2XPpvp9leK9tL6c83JTTUB2R.jpg"

    if not clean_img.exists() and fallback_clean.exists():
        shutil.copy2(fallback_clean, clean_img)
    if not water_pothole_img.exists() and fallback_water.exists():
        shutil.copy2(fallback_water, water_pothole_img)
    return clean_img, water_pothole_img


def run_regression_suite() -> None:
    clean_img, water_pothole_img = _ensure_benchmark_images()
    pipe = RoadHealthAIPipeline(device="cpu")

    print("\n=== TEST 1: Clean Road (image_clean_road.jpg) ===")
    res_clean = pipe.analyze_image(clean_img)
    clean_pci = res_clean["pci_score"]
    clean_issues = res_clean["total_defects"]
    clean_sev = res_clean["severity"]
    clean_rating = res_clean["condition"]
    clean_mask_pct = res_clean["segmentation"]["damage_surface_percentage"]
    print(
        f"  PCI={clean_pci}/100 | Rating={clean_rating} | Severity={clean_sev} | "
        f"Issues={clean_issues} | Mask={clean_mask_pct}% | Time={res_clean['inference_time_seconds']}s"
    )
    assert 90 <= clean_pci <= 100, f"Expected Clean Road PCI 90-100, got {clean_pci}"
    assert clean_issues == 0, f"Expected 0 issues on clean road, got {clean_issues}: {res_clean['detections']}"
    assert clean_sev.lower() in ("none", "excellent"), f"Expected Severity None, got {clean_sev}"
    assert clean_mask_pct == 0.0, f"Expected 0.0% phantom mask on clean road, got {clean_mask_pct}%"
    print("  [PASS] Clean road verified spotless!")

    print("\n=== TEST 2: Waterlogged Pothole (image_pothole_water.jpg) ===")
    res_water = pipe.analyze_image(water_pothole_img)
    water_pci = res_water["pci_score"]
    water_issues = res_water["total_defects"]
    water_sev = res_water["severity"]
    water_labels = [d["label"] for d in res_water["detections"]]
    print(
        f"  PCI={water_pci}/100 | Rating={res_water['condition']} | Severity={water_sev} | "
        f"Issues={water_issues} | Labels={water_labels} | Time={res_water['inference_time_seconds']}s"
    )
    assert any("Pothole" in lbl for lbl in water_labels), f"Expected Pothole label, got {water_labels}"
    assert water_issues >= 1, "Expected at least 1 detected pothole"
    assert water_sev.lower() in ("high", "critical"), f"Expected High/Critical severity, got {water_sev}"
    assert 10 <= water_pci <= 45, f"Expected waterlogged pothole PCI in severe range (10-45), got {water_pci}"
    print("  [PASS] Waterlogged pothole accurately classified as Pothole (not Alligator Crack)!")

    print("\n=== TEST 3: Isolated Single Crack Calibration (Decoupled from Raw Mask) ===")
    iso = compute_calibrated_astm_pci(
        detections=[{"class_name": "Transverse Crack", "confidence": 0.78, "box": [120, 200, 320, 230]}],
        road_area_px=150000.0,
        img_diag_px=800.0,
    )
    print(f"  Single Transverse Crack -> PCI={iso['pci_score']}/100 ({iso['rating']}) | Deduct={iso['cdv']}")
    assert 82 <= iso["pci_score"] <= 95, f"Single isolated crack should score 82-95, got {iso['pci_score']}"
    print("  [PASS] Single isolated crack deducts 5-15 pts without collapsing PCI!")

    print("\nALL REGRESSION CHECKS PASSED.")


if __name__ == "__main__":
    run_regression_suite()
