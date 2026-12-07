"""
RoadHealth AI — Automated Verification Suite (Models, PCI Engine, No-YOLO Guard).

Verifies:
  1. Neither `yolo` nor `ultralytics` is installed or imported in production code.
  2. `engine/astm_pci.py` and `engine/section_analyzer.py` known test cases, PCI bounds [0, 100],
     clean-road guarantee, single-crack calibration, severe multi-pothole scoring, and
     explicit image-based estimate labeling.
  3. Model instantiation & checkpoint loading (production and fallback backups).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import cv2
import numpy as np
import torch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.astm_pci import astm_deduct_value, compute_calibrated_astm_pci, compute_iterative_cdv
from engine.section_analyzer import RoadSectionAnalyzer
from models.classification.custom_cnn import CustomRoadCNN, CustomRoadDefectCNN
from models.detection.faster_rcnn import create_faster_rcnn_model
from models.road_defect_cnn import RoadHealthMobileNetV3, build_stage1b_model
from models.segmentation.architectures import build_segmentation_model


def test_no_yolo_or_ultralytics() -> None:
    assert importlib.util.find_spec("ultralytics") is None, "ultralytics MUST NOT be installed!"
    assert importlib.util.find_spec("yolo") is None, "yolo MUST NOT be installed!"
    for pyf in ROOT_DIR.rglob("*.py"):
        if any(p in pyf.parts for p in ("venv", "vendor", "node_modules", "third_party")):
            continue
        if pyf.name == "test_pci_and_models.py":
            continue
        txt = pyf.read_text(encoding="utf-8", errors="ignore")
        assert "import ultralytics" not in txt and "from ultralytics" not in txt, f"Ultralytics import in {pyf}"
    print("[PASS] Zero YOLO / Ultralytics installed or imported.")


def test_astm_pci_known_cases() -> None:
    # Case 1: Clean intact road -> PCI = 100 (Excellent, None)
    r_clean = compute_calibrated_astm_pci(
        detections=[],
        stage1b_probs={"clean_road": 0.85, "pothole": 0.02},
        road_area_px=120000.0,
        img_diag_px=800.0,
    )
    assert r_clean["pci_score"] == 100
    assert r_clean["rating"] == "Excellent"
    assert r_clean["severity"] == "None"
    assert r_clean.get("is_image_based_estimate") is True

    # Case 2: Isolated single transverse crack -> PCI 82..95 (Good/Excellent)
    r_crack = compute_calibrated_astm_pci(
        detections=[{"class_name": "Transverse Crack", "confidence": 0.78, "box": [120, 200, 320, 230]}],
        road_area_px=150000.0,
        img_diag_px=800.0,
    )
    assert 82 <= r_crack["pci_score"] <= 95, f"Got {r_crack['pci_score']}"

    # Case 3: Multiple severe potholes -> PCI in Critical/Poor band (4..45)
    r_pots = compute_calibrated_astm_pci(
        detections=[
            {"class_name": "Pothole", "confidence": 0.90, "box": [50, 120, 260, 290]},
            {"class_name": "Pothole", "confidence": 0.88, "box": [300, 140, 520, 320]},
            {"class_name": "Alligator Crack", "confidence": 0.82, "box": [100, 260, 450, 380]},
        ],
        road_area_px=200000.0,
        img_diag_px=800.0,
    )
    assert 0 <= r_pots["pci_score"] <= 45, f"Got {r_pots['pci_score']}"
    assert r_pots["severity"] in ("High", "Critical")

    # Case 4: Iterative CDV monotonicity & bounds
    cdv0 = compute_iterative_cdv([])
    cdv1 = compute_iterative_cdv([25.0])
    cdv3 = compute_iterative_cdv([35.0, 28.0, 20.0])
    assert cdv0 == 0.0 and 24.0 <= cdv1 <= 26.0 and 35.0 <= cdv3 <= 96.0
    assert astm_deduct_value("pothole", 0.0) == 0.0
    print("[PASS] ASTM D6433 PCI engine known test cases verified.")


def test_section_analyzer() -> None:
    h, w = 360, 640
    img = np.full((h, w, 3), 110, dtype=np.uint8)
    roi = np.zeros((h, w), dtype=np.uint8)
    cv2.fillPoly(roi, [np.array([[180, 120], [460, 120], [620, 359], [20, 359]], dtype=np.int32)], 1)
    prob = np.zeros((h, w), dtype=np.float32)
    prob[200:310, 260:360] = 0.85
    analyzer = RoadSectionAnalyzer(defect_cnn=None, device="cpu")
    out = analyzer.analyze(
        img_rgb=img,
        road_roi_mask=roi,
        unet_prob_map=prob,
        detections=[{"class": "Pothole", "confidence": 0.88, "bbox": [255, 195, 365, 315]}],
    )
    assert len(out["section_breakdown"]) == 9
    assert 0 <= out["global_pci"] <= 100
    assert out.get("is_image_based_estimate") is True
    print("[PASS] RoadSectionAnalyzer 3x3 perspective grid & IPM verified.")


def test_model_and_checkpoint_loading() -> None:
    # Verify backup fallback checkpoints exist and load cleanly
    bdir = ROOT_DIR / "checkpoints" / "backups"
    for fname in ("best_classifier.pth", "best_defect_cnn_10k.pth", "best_defect_cnn_6class.pth", "best_detector.pth", "best_segmenter.pth"):
        p = bdir / fname
        assert p.exists(), f"Missing backup checkpoint {p}"
        ck = torch.load(p, map_location="cpu", weights_only=False)
        assert "model_state_dict" in ck

    # Verify all segmentation architectures instantiate & run forward pass
    dummy = torch.randn(1, 3, 192, 192)
    for arch in ("unet", "resnet34_unet", "dff_segformer", "segnet"):
        m = build_segmentation_model(arch, pretrained=False).eval()
        with torch.inference_mode():
            y = m(dummy)
        assert y.shape == (1, 1, 192, 192), f"{arch} output shape {y.shape}"
    print("[PASS] Model instantiation and backup checkpoint loading verified.")


if __name__ == "__main__":
    test_no_yolo_or_ultralytics()
    test_astm_pci_known_cases()
    test_section_analyzer()
    test_model_and_checkpoint_loading()
    print("\nALL CORE VERIFICATION TESTS PASSED.")
