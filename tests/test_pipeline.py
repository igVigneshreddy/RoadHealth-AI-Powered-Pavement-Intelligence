"""
Unit & Integration Tests for the Non-YOLO Road Health & Defect Analysis System (`tests/test_pipeline.py`).

Verifies:
  1. Zero YOLO / Ultralytics anywhere in `src/`, `main.py`, or installed packages.
  2. Tensor shapes across encoder, bottleneck, and decoder for UNet (transposed & bilinear),
     ResNet34UNet, and DeepLabV3Plus (with ASPP).
  3. Composite Focal + Soft Dice loss convergence and IoU/Dice improvement on synthetic 256x256 masks.
  4. Dataset & Albumentations outdoor augmentation pipeline (`CLAHE`, `RandomBrightnessContrast`,
     `MotionBlur`, `Perspective`), plus compatibility with `segmentation_splits.json` if present.
  5. Quantitative OpenCV severity extraction (`analyze_mask_severity`):
     - Crack skeletonization length & distance-transform aperture width
     - Alligator patch count & area
     - Pothole contour bounding box, convex hull deficit, equivalent diameter
     - Deduct Value formula & Road Condition classification
  6. End-to-end single-pass CLI (`main.py`) on synthetic image and synthetic `.mp4` video
     (verifying each sampled frame is inspected strictly once, with JSON output).
"""

from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest
import torch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from main import main as cli_main
from src.data.dataset import RoadDefectDataset, build_road_transforms
from src.metrics.losses import (
    CompositeFocalDiceLoss,
    compute_class_weights,
    compute_segmentation_metrics,
)
from src.models import DeepLabV3Plus, ResNet34UNet, UNet, build_road_segmentation_model
from src.pipeline.road_gate import estimate_skin_occlusion_pct, evaluate_road_and_photobomb_gate
from src.pipeline.severity import analyze_mask_severity


def test_zero_yolo_constraint() -> None:
    assert importlib.util.find_spec("ultralytics") is None
    assert importlib.util.find_spec("yolo") is None
    for pyf in (ROOT_DIR / "src").rglob("*.py"):
        txt = pyf.read_text(encoding="utf-8")
        assert "ultralytics" not in txt.lower(), f"Forbidden YOLO reference in {pyf}"
    main_txt = (ROOT_DIR / "main.py").read_text(encoding="utf-8")
    assert "ultralytics" not in main_txt.lower()


@pytest.mark.parametrize("bilinear", [False, True])
def test_unet_tensor_shapes_encoder_bottleneck_decoder(bilinear: bool) -> None:
    model = UNet(
        in_channels=3,
        num_classes=4,
        features=(16, 32, 64, 128),
        bilinear=bilinear,
        dropout_rate=0.1,
    )
    x = torch.randn(2, 3, 256, 256)
    logits, info = model.forward_with_features(x)

    assert logits.shape == (2, 4, 256, 256)
    assert info["encoder_shapes"] == [
        (2, 16, 256, 256),
        (2, 32, 128, 128),
        (2, 64, 64, 64),
        (2, 128, 32, 32),
    ]
    assert info["bottleneck_shape"] == (2, 256, 16, 16)
    assert info["decoder_shapes"] == [
        (2, 128, 32, 32),
        (2, 64, 64, 64),
        (2, 32, 128, 128),
        (2, 16, 256, 256),
    ]

    # Verify non-power-of-two odd spatial size alignment
    odd_x = torch.randn(1, 3, 253, 261)
    assert model(odd_x).shape == (1, 4, 253, 261)


def test_resnet34_unet_and_deeplabv3plus_shapes() -> None:
    x = torch.randn(2, 3, 256, 256)

    r_unet = ResNet34UNet(num_classes=4, pretrained=False, bilinear=True, dropout_rate=0.1)
    r_logits, r_info = r_unet.forward_with_features(x)
    assert r_logits.shape == (2, 4, 256, 256)
    assert r_info["bottleneck_shape"] == (2, 512, 8, 8)
    assert len(r_info["encoder_shapes"]) == 4
    assert len(r_info["decoder_shapes"]) == 4

    dl = DeepLabV3Plus(num_classes=4, backbone="resnet34", pretrained=False, output_stride=16, aspp_channels=64)
    dl_logits, dl_info = dl.forward_with_features(x)
    assert dl_logits.shape == (2, 4, 256, 256)
    assert dl_info["bottleneck_shape"] == (2, 64, 16, 16)

    # Factory check
    assert isinstance(build_road_segmentation_model("deeplabv3plus", num_classes=4), DeepLabV3Plus)


def test_composite_loss_convergence_on_synthetic_256x256() -> None:
    torch.manual_seed(42)
    # Create a deterministic synthetic image + 4-class 256x256 mask
    img = torch.zeros(1, 3, 256, 256, dtype=torch.float32)
    mask = torch.zeros(1, 256, 256, dtype=torch.long)

    # Class 1 crack stripe
    mask[:, 120:124, 30:220] = 1
    img[:, 0, 120:124, 30:220] = 2.0
    # Class 2 alligator patch
    mask[:, 30:70, 30:80] = 2
    img[:, 1, 30:70, 30:80] = 2.0
    # Class 3 pothole circle
    yy, xx = np.ogrid[:256, :256]
    circle = ((yy - 190) ** 2 + (xx - 170) ** 2) <= 20 ** 2
    mask[:, circle] = 3
    img[:, 2, circle] = 2.0

    weights = compute_class_weights(mask, num_classes=4)
    assert weights[1] > weights[0], "Rare crack class must receive higher weight than background"

    model = UNet(in_channels=3, num_classes=4, features=(8, 16, 32), bilinear=True)
    criterion = CompositeFocalDiceLoss(lambda_dice=1.0, class_weights=weights)
    optimizer = torch.optim.Adam(model.parameters(), lr=3e-2)

    losses = []
    for _ in range(45):
        optimizer.zero_grad()
        logits = model(img)
        loss = criterion(logits, mask)
        loss.backward()
        optimizer.step()
        losses.append(float(loss.item()))

    assert losses[-1] < losses[0] * 0.10, f"Expected strong convergence, got {losses[0]:.4f} -> {losses[-1]:.4f}"
    with torch.inference_mode():
        model.eval()
        metrics = compute_segmentation_metrics(model(img), mask, num_classes=4)
    assert metrics["fg_dice"] > 0.90, f"Expected fg_dice > 0.90 after convergence, got {metrics}"


def test_dataset_pipeline_and_albumentations() -> None:
    rgb = np.full((300, 400, 3), 120, dtype=np.uint8)
    mask = np.zeros((300, 400), dtype=np.uint8)
    mask[140:144, 50:350] = 1
    mask[50:100, 50:120] = 2
    cv2.circle(mask, (260, 210), 25, 3, -1)

    ds_train = RoadDefectDataset(samples=[(rgb, mask), (rgb, mask)], img_size=256, is_train=True)
    img_t, msk_t = ds_train[0]
    assert img_t.shape == (3, 256, 256) and img_t.dtype == torch.float32
    assert msk_t.shape == (256, 256) and msk_t.dtype == torch.int64
    assert set(torch.unique(msk_t).tolist()).issubset({0, 1, 2, 3})

    # Verify transforms contain outdoor augmentations
    tf = build_road_transforms(img_size=256, is_train=True)
    tf_names = {type(t).__name__ for t in tf.transforms}
    assert {"CLAHE", "RandomBrightnessContrast", "MotionBlur", "Perspective"}.issubset(tf_names)


def test_severity_geometry_on_dummy_masks() -> None:
    mask = np.zeros((400, 400), dtype=np.uint8)
    # 1. Horizontal crack of known length 200 px and thickness 4 px
    cv2.line(mask, (50, 80), (250, 80), 1, thickness=4)
    # 2. Alligator cracking block 60x50 = 3000 px
    mask[140:200, 40:90] = 2
    # 3. Circular pothole radius 30 px -> area ~ pi * 30^2 = 2827.4 px, eq_diameter ~ 60 px
    cv2.circle(mask, (260, 260), 30, 3, -1)

    sev = analyze_mask_severity(mask, pixels_per_cm=10.0, alpha=8.0, beta=180.0, gamma=350.0)
    cracks = sev["cracks"]
    allig = sev["alligator"]
    potholes = sev["potholes"]
    pdi = sev["pavement_distress_index"]

    assert 180.0 <= cracks["crack_length_px"] <= 225.0, f"Unexpected crack length: {cracks}"
    assert 2.0 <= cracks["mean_width_px"] <= 6.0, f"Unexpected crack width: {cracks}"
    assert allig["alligator_patch_count"] == 1
    assert allig["alligator_area_px"] == 3000
    assert potholes["pothole_count"] == 1

    ph0 = potholes["potholes"][0]
    expected_area = math.pi * (30.0 ** 2)
    assert abs(ph0["area_px"] - expected_area) / expected_area < 0.08
    assert 56.0 <= ph0["equivalent_diameter_px"] <= 64.0
    assert 0.0 <= ph0["convex_hull_deficit"] <= 0.1

    # Verify Deduct Value formula exactly matches alpha*L/A + beta*Allig/A + gamma*Pot/A
    area_m2 = (400 * 400) / (1000.0 ** 2)
    expected_dv = (
        8.0 * (cracks["crack_length_m"] / area_m2)
        + 180.0 * (allig["alligator_area_m2"] / area_m2)
        + 350.0 * (potholes["pothole_total_area_m2"] / area_m2)
    )
    assert abs(pdi["deduct_value"] - expected_dv) < 0.25
    assert pdi["road_condition"] in ("Good", "Fair", "Poor")


def test_cli_single_pass_image_and_video(tmp_path: Path) -> None:
    # Synthetic image
    img_path = tmp_path / "road_test.png"
    cv2.imwrite(str(img_path), np.full((256, 256, 3), 110, dtype=np.uint8))
    out_dir = tmp_path / "out"

    rc_img = cli_main([
        "--input", str(img_path),
        "--arch", "unet",
        "--bilinear",
        "--output-dir", str(out_dir),
        "--device", "cpu",
    ])
    assert rc_img == 0
    img_summary = json.loads((out_dir / "road_test_summary.json").read_text(encoding="utf-8"))
    assert img_summary["yolo_present"] is False
    assert (out_dir / "road_test_analyzed.png").exists()

    # Synthetic 6-frame video -> stride=2 -> must analyze strictly 3 unique frames once
    vid_path = tmp_path / "dashcam_test.mp4"
    writer = cv2.VideoWriter(str(vid_path), cv2.VideoWriter_fourcc(*"mp4v"), 10.0, (256, 256))
    for i in range(6):
        frame = np.full((256, 256, 3), 90 + i * 10, dtype=np.uint8)
        writer.write(frame)
    writer.release()

    rc_vid = cli_main([
        "--input", str(vid_path),
        "--arch", "deeplabv3plus",
        "--frame-stride", "2",
        "--max-frames", "10",
        "--output-dir", str(out_dir),
        "--device", "cpu",
    ])
    assert rc_vid == 0
    vid_summary = json.loads((out_dir / "dashcam_test_summary.json").read_text(encoding="utf-8"))
    assert vid_summary["mode"] == "video_single_pass"
    assert vid_summary["frames_analyzed_once"] == 3
    frame_indices = [f["frame_index"] for f in vid_summary["frames"]]
    assert frame_indices == [0, 2, 4]
    assert len(set(frame_indices)) == len(frame_indices)
    assert (out_dir / "dashcam_test_analyzed.mp4").exists()


def test_road_gate_and_anti_photobombing() -> None:
    # 1. Valid textured road frame -> accepted
    rng = np.random.default_rng(7)
    road_bgr = rng.integers(75, 115, size=(240, 320, 3), dtype=np.uint8)
    cv2.line(road_bgr, (20, 200), (300, 40), (45, 45, 45), 4)
    road_mask = np.zeros((240, 320), dtype=np.uint8)
    road_mask[100:, :] = 1
    ok_gate = evaluate_road_and_photobomb_gate(
        bgr=road_bgr,
        road_mask=road_mask,
        stage0_stats={"mean_road_prob": 0.72, "p90_road_prob": 0.91, "person_pct": 0.0, "obstacle_pct": 0.0},
    )
    assert ok_gate["is_road"] is True
    assert ok_gate["gate_status"] == "road_ok"

    # 2. Photobombing person obstructing frame -> rejected
    pb_gate = evaluate_road_and_photobomb_gate(
        bgr=road_bgr,
        road_mask=road_mask,
        ignored_objects=["person"],
        stage0_stats={"mean_road_prob": 0.25, "p90_road_prob": 0.40, "person_pct": 28.5, "obstacle_pct": 30.0},
    )
    assert pb_gate["is_road"] is False
    assert pb_gate["photobomb_blocked"] is True
    assert pb_gate["gate_status"] == "photobomb_blocked"

    # 3. Close-up skin / selfie photobomb -> rejected
    skin_bgr = np.full((240, 320, 3), (135, 165, 215), dtype=np.uint8)  # BGR warm skin tone
    cv2.rectangle(skin_bgr, (20, 20), (300, 220), (130, 160, 210), -1)
    assert estimate_skin_occlusion_pct(skin_bgr) > 50.0
    skin_gate = evaluate_road_and_photobomb_gate(
        bgr=skin_bgr,
        road_mask=np.zeros((240, 320), dtype=np.uint8),
        stage0_stats={"mean_road_prob": 0.01, "p90_road_prob": 0.03, "person_pct": 0.0, "obstacle_pct": 0.0},
    )
    assert skin_gate["is_road"] is False
    assert skin_gate["photobomb_blocked"] is True

    # 4. Random non-road flat/wall frame -> rejected
    wall_bgr = np.full((240, 320, 3), 210, dtype=np.uint8)
    wall_gate = evaluate_road_and_photobomb_gate(
        bgr=wall_bgr,
        road_mask=np.zeros((240, 320), dtype=np.uint8),
        stage0_stats={"mean_road_prob": 0.0, "p90_road_prob": 0.02, "person_pct": 0.0, "obstacle_pct": 0.0},
    )
    assert wall_gate["is_road"] is False
    assert wall_gate["gate_status"] == "not_road"
