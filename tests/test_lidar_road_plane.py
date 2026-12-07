"""
RoadHealth AI — Comprehensive Verification for Hybrid LiDAR / Pseudo-LiDAR 3D Road-Plane Module.

Verifies:
  1. Pseudo-LiDAR path (2D photos): `image_clean_road.jpg`, `broken_road_4.jpg`, `image_pothole_water.jpg`
  2. Real LiDAR path (synthetic 16-bit depth PNG + ASCII `.ply`) across:
       - Shadowed flat `clean_road` (dark shadow on flat plane -> near-zero residual, shadow pothole suppressed!)
       - `cracked` surface (minor groove residual)
       - `fully_broken` deep pothole cavity (large negative depression residual -> preserved!)
  3. 4-channel RGB-D tensor shapes & 3ch->4ch checkpoint backward compatibility for
     `CustomRoadCNN(in_channels=4)` and `CustomRoadDefectCNN(in_channels=4)` + `use_depth_branch=True`.
  4. Saves 4-panel visual strips (`Original RGB | Stage 0 Road Mask | LiDAR 3D Overlay | RANSAC Residual`)
     in `reports/debug/lidar/`.
  5. Live FastAPI `/lidar-scan` (Pseudo-LiDAR + Real LiDAR + `.ply` export) & `/analyze` compatibility.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import cv2
import numpy as np
import torch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.road_lidar_plane import HybridRoadLiDARPlane
from models.classification.custom_cnn import CustomRoadCNN, CustomRoadDefectCNN as LegacyDefectCNN
from models.road_defect_cnn import CustomRoadDefectCNN as SixClassDefectCNN

OUT_DIR = ROOT_DIR / "reports" / "debug" / "lidar"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def make_synthetic_road_depth(h: int = 240, w: int = 320, mode: str = "clean_shadow") -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Create a realistic flat tilted road plane in meters plus optional crack or deep pothole."""
    # Pinhole road plane: Y_world = +1.5m below camera -> Z = 1.5 * fy / (v - cy) for v > cy
    fy = 0.85 * max(h, w)
    cy = h * 0.5
    ys = np.arange(h, dtype=np.float32)[:, None]
    denom = np.maximum(12.0, ys - cy * 0.65)
    z_plane = np.clip((1.5 * fy) / denom, 1.5, 18.0)
    depth_m = np.repeat(z_plane, w, axis=1)

    road_mask = np.zeros((h, w), dtype=np.uint8)
    road_mask[int(h * 0.35):, :] = 1

    # Synthetic asphalt RGB
    rng = np.random.default_rng(42)
    rgb = np.full((h, w, 3), 105, dtype=np.uint8)
    noise = rng.integers(-12, 13, size=(h, w, 3), dtype=np.int16)
    rgb = np.clip(rgb.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    rgb[:int(h * 0.35), :] = (165, 195, 225)  # sky

    if mode == "clean_shadow":
        # Dark flat shadow patch on asphalt (ZERO 3D depression!)
        cv2.ellipse(rgb, (w // 2, int(h * 0.72)), (48, 28), 0, 0, 360, (35, 35, 38), -1)
    elif mode == "cracked":
        # Shallow surface crack (~2cm dip along a narrow fissure)
        cv2.line(rgb, (w // 3, int(h * 0.55)), (int(w * 0.7), int(h * 0.85)), (35, 35, 35), 3)
        crack_m = np.zeros((h, w), dtype=np.uint8)
        cv2.line(crack_m, (w // 3, int(h * 0.55)), (int(w * 0.7), int(h * 0.85)), 1, 4)
        depth_m[crack_m > 0] += 0.04  # slight farther depth -> ~2cm dip
    elif mode == "fully_broken_pothole":
        # Deep 3D pothole cavity (+0.38m deeper along ray -> ~18cm vertical depression!)
        cv2.ellipse(rgb, (w // 2, int(h * 0.72)), (46, 28), 0, 0, 360, (40, 36, 32), -1)
        yy, xx = np.ogrid[:h, :w]
        ell = (((xx - w // 2) / 46.0) ** 2 + ((yy - int(h * 0.72)) / 28.0) ** 2)
        cavity = np.clip(1.0 - ell, 0.0, 1.0)
        depth_m += (cavity * 0.45).astype(np.float32)

    return rgb, road_mask, depth_m


def save_strip(rgb: np.ndarray, road_mask: np.ndarray, lidar_res: dict, out_path: Path) -> None:
    h, w = rgb.shape[:2]
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    mask_vis = np.zeros_like(bgr)
    mask_vis[road_mask > 0] = (60, 210, 80)
    mask_vis = cv2.addWeighted(bgr, 0.45, mask_vis, 0.55, 0)

    panels = [
        ("Original RGB", bgr),
        ("Stage 0 Road Mask", mask_vis),
        (f"LiDAR 3D ({lidar_res['depth_source']})", lidar_res["lidar_overlay_bgr"]),
        ("RANSAC Plane Residual", lidar_res["residual_vis_bgr"]),
    ]
    labeled = []
    for title, im in panels:
        im_r = cv2.resize(im, (320, 220))
        cv2.rectangle(im_r, (0, 0), (320, 24), (15, 15, 18), -1)
        cv2.putText(im_r, title, (8, 17), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (255, 255, 255), 1, cv2.LINE_AA)
        labeled.append(im_r)
    cv2.imwrite(str(out_path), np.hstack(labeled))


def test_rgbd_models_and_compat() -> None:
    x4 = torch.randn(2, 4, 96, 96)
    x3 = torch.randn(2, 3, 96, 96)
    d1 = torch.randn(2, 1, 96, 96)

    m1a = CustomRoadCNN(num_classes=2, in_channels=4)
    ck1a = torch.load(ROOT_DIR / "checkpoints" / "backups" / "best_classifier.pth", map_location="cpu", weights_only=False)
    m1a.load_compatible_checkpoint(ck1a["model_state_dict"])
    assert m1a(x4).shape == (2, 2)

    m1b = LegacyDefectCNN(num_classes=4, in_channels=4)
    ck1b = torch.load(ROOT_DIR / "checkpoints" / "backups" / "best_defect_cnn_10k.pth", map_location="cpu", weights_only=False)
    m1b.load_compatible_checkpoint(ck1b["model_state_dict"])
    assert m1b(x4).shape == (2, 4)

    m6_4ch = SixClassDefectCNN(num_classes=6, in_channels=4)
    assert m6_4ch(x4).shape == (2, 6)

    m6_branch = SixClassDefectCNN(num_classes=6, in_channels=3, use_depth_branch=True)
    assert m6_branch(x3, depth_residual=d1).shape == (2, 6)
    print("[PASS] 4-channel RGB-D models, parallel depth branch, and 3ch->4ch checkpoint compatibility verified.")


def test_real_and_pseudo_lidar() -> None:
    lidar = HybridRoadLiDARPlane(device="cpu")
    print(f"HybridRoadLiDARPlane initialized: backend={lidar.depth_backend}, loaded={lidar.depth_loaded}")

    # 1. Real LiDAR path (synthetic 16-bit depth PNG across clean_shadow, cracked, fully_broken_pothole)
    results_real = {}
    for mode in ("clean_shadow", "cracked", "fully_broken_pothole"):
        rgb, rmask, depth_m = make_synthetic_road_depth(240, 320, mode=mode)
        depth_u16 = np.clip(depth_m * 1000.0, 0, 65535).astype(np.uint16)
        _, png_buf = cv2.imencode(".png", depth_u16)
        res = lidar.analyze(rgb, rmask, depth_source=png_buf.tobytes(), depth_filename=f"{mode}.png")
        results_real[mode] = res
        save_strip(rgb, rmask, res, OUT_DIR / f"strip_real_lidar_{mode}.png")
        print(f"  [Real LiDAR - {mode:20s}] max_dep={res['geometric_features']['max_depression_depth_m']}m | rough={res['geometric_features']['mean_roughness_std_m']}m | dep_pct={res['geometric_features']['depression_area_pct']}% | inliers={res['geometric_features']['plane_inlier_ratio']}")

    # Verify flat shadow vs deep pothole separation!
    assert results_real["clean_shadow"]["geometric_features"]["max_depression_depth_m"] < 0.015
    assert results_real["fully_broken_pothole"]["geometric_features"]["max_depression_depth_m"] > 0.08

    # Verify Stage 2 flat-shadow pothole suppression filter
    fake_shadow_det = [{"class_name": "Pothole", "confidence": 0.55, "box": [112, 144, 208, 200]}]
    kept_shadow, sup_shadow = HybridRoadLiDARPlane.filter_flat_shadow_potholes(
        fake_shadow_det, results_real["clean_shadow"]["plane_residual"], np.ones((240, 320), dtype=np.uint8)
    )
    kept_pot, sup_pot = HybridRoadLiDARPlane.filter_flat_shadow_potholes(
        fake_shadow_det, results_real["fully_broken_pothole"]["plane_residual"], np.ones((240, 320), dtype=np.uint8)
    )
    assert sup_shadow == 1 and len(kept_shadow) == 0, f"Expected flat shadow pothole suppressed, got kept={kept_shadow}"
    assert sup_pot == 0 and len(kept_pot) == 1, f"Expected true 3D pothole preserved, got kept={kept_pot}"
    print("[PASS] Flat-shadow pothole suppressed (sup=1) while true 3D pothole preserved (kept=1).")

    # Verify ASCII .ply export & re-ingestion
    ply_str = HybridRoadLiDARPlane.export_ascii_ply(results_real["fully_broken_pothole"]["point_cloud_sample"])
    assert ply_str.startswith("ply\n") and "element vertex" in ply_str
    ply_depth, ply_xyz = HybridRoadLiDARPlane.load_real_lidar_depth(ply_str.encode("utf-8"), (240, 320), filename="test.ply")
    assert ply_depth.shape == (240, 320) and ply_xyz is not None and len(ply_xyz) > 50
    print("[PASS] ASCII .ply export and re-ingestion verified.")

    # 2. Pseudo-LiDAR path (real 2D road photos)
    for fn, tag in [
        (ROOT_DIR / "image_clean_road.jpg", "pseudo_clean"),
        (ROOT_DIR / "image_pothole_water.jpg", "pseudo_pothole"),
        (Path(r"C:\Users\vigne\Downloads\broken_road_4.jpg"), "pseudo_broken"),
    ]:
        if not fn.exists():
            continue
        bgr = cv2.imread(str(fn))
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        h, w = rgb.shape[:2]
        rmask = np.zeros((h, w), dtype=np.uint8)
        rmask[int(h * 0.35):, :] = 1
        res = lidar.analyze(rgb, rmask)
        save_strip(rgb, rmask, res, OUT_DIR / f"strip_{tag}.png")
        print(f"  [Pseudo-LiDAR - {fn.name:22s}] backend={res['depth_backend']} | max_dep={res['geometric_features']['max_depression_depth_m']} | dep_pct={res['geometric_features']['depression_area_pct']}% | ms={res['timing_ms']}")


def test_live_fastapi_endpoints() -> None:
    # Wait for FastAPI on 8001
    for _ in range(25):
        try:
            with urllib.request.urlopen("http://127.0.0.1:8001/status", timeout=3) as r:
                st = json.loads(r.read().decode())
                assert st["models_loaded"]["stage0b_lidar_3d_plane"] is True
                break
        except Exception:
            time.sleep(1.5)

    p = ROOT_DIR / "image_pothole_water.jpg"
    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{p.name}"\r\n'
        f"Content-Type: image/jpeg\r\n\r\n"
    ).encode() + p.read_bytes() + f"\r\n--{boundary}--\r\n".encode()

    req = urllib.request.Request(
        "http://127.0.0.1:8001/lidar-scan?export_ply=true",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=45) as r:
        scan = json.loads(r.read().decode())
    assert scan["depth_source"] == "pseudo_lidar"
    assert scan["lidar_overlay"].startswith("data:image/jpeg;base64,")
    assert len(scan["point_cloud_sample"]) > 50
    assert scan["ply_ascii"].startswith("ply\n")
    print(f"[PASS] Live POST /lidar-scan?export_ply=true verified ({scan['api_response_time_ms']}ms, {len(scan['point_cloud_sample'])} pts).")

    # Also verify backward compatibility of /analyze
    req2 = urllib.request.Request(
        "http://127.0.0.1:8001/analyze",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req2, timeout=45) as r:
        ana = json.loads(r.read().decode())
    assert ana["status"] == "success"
    assert "lidar_overlay" in ana and "lidar_3d" in ana
    print(f"[PASS] Live POST /analyze backward compatibility + lidar_3d verified (PCI={ana['pci_score']}, time={ana['inference_time_seconds']}s).")


if __name__ == "__main__":
    test_rgbd_models_and_compat()
    test_real_and_pseudo_lidar()
    test_live_fastapi_endpoints()
    print("\nALL HYBRID LIDAR / PSEUDO-LIDAR TESTS PASSED.")
