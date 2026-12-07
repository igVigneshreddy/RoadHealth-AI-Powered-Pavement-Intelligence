import os
import sys
import io
import time
import base64
import tempfile
from pathlib import Path
from typing import Optional, List
import cv2
import numpy as np
from PIL import Image
from dotenv import load_dotenv
from fastapi import FastAPI, File, UploadFile, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import uvicorn

# Ensure capstone root is accessible dynamically (no hardcoded machine paths)
CAPSTONE_ROOT = Path(os.getenv("ROADHEALTH_ROOT", str(Path(__file__).resolve().parents[2])))
sys.path.insert(0, str(CAPSTONE_ROOT))

ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
ALLOWED_VIDEO_EXTS = {".mp4", ".mov", ".avi", ".webm", ".mkv", ".3gp"}
MAX_IMAGE_BYTES = int(os.getenv("ROADHEALTH_MAX_IMAGE_BYTES", str(25 * 1024 * 1024)))


def _validate_and_open_image(file: UploadFile, contents: bytes) -> Image.Image:
    if not contents:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(contents) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail=f"Image exceeds maximum size ({MAX_IMAGE_BYTES // (1024*1024)} MB).")
    ext = os.path.splitext((file.filename or "").lower())[1]
    if ext and ext not in ALLOWED_IMAGE_EXTS:
        raise HTTPException(status_code=415, detail=f"Unsupported image format '{ext}'. Allowed: {sorted(ALLOWED_IMAGE_EXTS)}.")
    try:
        img = Image.open(io.BytesIO(contents))
        img.verify()
        img = Image.open(io.BytesIO(contents)).convert("RGB")
        return img
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Corrupted or unreadable image file: {exc}")

from inference.road_analysis import RoadHealthAIPipeline, DEFECT_CLASSES
from src.pipeline.severity import analyze_cracks, analyze_potholes
from src.pipeline.road_gate import evaluate_road_and_photobomb_gate

# Load environment variables
load_dotenv()
load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

app = FastAPI(
    title="RoadHealth AI - Custom Vision System (Custom CNN + Faster R-CNN + U-Net)",
    description="Three-Stage Computer Vision & Pavement Monitoring System without YOLO."
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# -------------------------------------------------------------
# 1. Pipeline Initialization (Single Instance Reused Efficiently)
# -------------------------------------------------------------
print("[STARTUP] Initializing RoadHealth AI Multi-Model Vision Engine (Custom CNN, Faster R-CNN, U-Net)...")
pipeline = RoadHealthAIPipeline(device="cpu")

# -------------------------------------------------------------
# 2. Status & Health Endpoints
# -------------------------------------------------------------
@app.get("/")
def read_root():
    return {
        "status": "ok",
        "service": "RoadHealth AI - Custom Deep Learning Vision Gateway",
        "models": {
            "stage_1a_suitability_cnn": "CustomRoadCNN (Suitability & Anti-Spam Verification)",
            "stage_1b_defect_cnn_10k": "CustomRoadDefectCNN (Residual-SE CNN trained on 10,000+ road images)",
            "stage_2_detector": "Faster R-CNN with Feature Pyramid Network (FPN, CNN-Calibrated)",
            "stage_3_segmenter": "Custom U-Net (Pixel-Level Road Damage)",
            "standards_engine": "ASTM D6433 Pavement Condition Index (PCI)"
        },
        "yolo_present": False,
        "device": str(pipeline.device)
    }

@app.get("/status")
def model_status():
    metrics_path = CAPSTONE_ROOT / "outputs" / "consolidated_evaluation_report.json"
    metrics = {}
    if metrics_path.exists():
        import json
        metrics = json.loads(metrics_path.read_text())

    return {
        "status": "online",
        "yolo_present": False,
        "models_loaded": {
            "stage0_cityscapes_segformer": getattr(pipeline, "road_segmenter", None) is not None,
            "stage0b_lidar_3d_plane": getattr(pipeline, "lidar_plane", None) is not None,
            "lidar_depth_backend": getattr(getattr(pipeline, "lidar_plane", None), "depth_backend", None),
            "custom_cnn_suitability": pipeline.classifier is not None,
            "custom_defect_cnn_10k": pipeline.defect_cnn_loaded,
            "custom_defect_cnn_6class": pipeline.defect_cnn_6class_loaded,
            "faster_rcnn": pipeline.detector is not None,
            "segmenter": pipeline.segmenter is not None,
            "segmenter_arch": getattr(pipeline, "segmenter_arch", "unet"),
        },
        "checkpoints": {
            "detector": getattr(pipeline, "detector_ckpt_name", "best_detector.pth"),
            "segmenter": getattr(pipeline, "segmenter_ckpt_name", "best_segmenter.pth"),
        },
        "evaluation_metrics": metrics
    }

# -------------------------------------------------------------
# 3. Stage 1: Dedicated Image Classification Endpoint
# -------------------------------------------------------------
@app.post("/classify")
async def classify_road(file: UploadFile = File(...)):
    """Stage 1: Custom CNN classification of road suitability and pavement type."""
    t0 = time.perf_counter()
    contents = await file.read()
    pil_img = _validate_and_open_image(file, contents)

    suitability = pipeline.check_suitability(pil_img)
    defect_probs = pipeline.classify_defects_cnn(pil_img)

    # Determine pavement type
    bgr = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    pavement_type = "Asphalt" if np.mean(gray) < 160 else "Concrete (PCC)"

    return {
        "filename": file.filename,
        "suitability": suitability,
        "pavement_type": pavement_type,
        "defect_probabilities": defect_probs,
        "api_response_time_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "model": "CustomRoadCNN + CustomRoadDefectCNN + RoadHealthMobileNetV3"
    }

# -------------------------------------------------------------
# 4. Stage 2: Dedicated Faster R-CNN Object Detection Endpoint
# -------------------------------------------------------------
@app.post("/detect")
async def detect_damage(file: UploadFile = File(...)):
    """Stage 2: Faster R-CNN detection of road distress bounding boxes."""
    t0 = time.perf_counter()
    contents = await file.read()
    pil_img = _validate_and_open_image(file, contents)
    detections = pipeline.detect_defects(pil_img, conf_thresh=0.20)

    return {
        "filename": file.filename,
        "total_defects_found": len(detections),
        "detections": detections,
        "api_response_time_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "model": f"Faster R-CNN MobileNetV3-FPN ({getattr(pipeline, 'detector_ckpt_name', 'best_detector.pth')})"
    }

# -------------------------------------------------------------
# 5. Stage 3: Dedicated Segmentation Endpoint
# -------------------------------------------------------------
@app.post("/segment")
async def segment_damage(file: UploadFile = File(...)):
    """Stage 3: Pixel-level road damage segmentation (centralized model threshold)."""
    t0 = time.perf_counter()
    contents = await file.read()
    pil_img = _validate_and_open_image(file, contents)
    seg_res = pipeline.segment_damage(pil_img, threshold=pipeline.seg_threshold)

    # Base64 mask preview
    _, buf = cv2.imencode(".png", seg_res["mask"] * 255)
    b64_mask = base64.b64encode(buf).decode("utf-8")

    return {
        "filename": file.filename,
        "threshold": seg_res["threshold"],
        "damage_pixel_count": seg_res["damage_pixel_count"],
        "damage_surface_percentage": seg_res["damage_percentage"],
        "mask_png_base64": f"data:image/png;base64,{b64_mask}",
        "api_response_time_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "model": f"{getattr(pipeline, 'segmenter_arch', 'unet')} ({getattr(pipeline, 'segmenter_ckpt_name', 'best_segmenter.pth')})"
    }

# -------------------------------------------------------------
# 5B. Hybrid LiDAR / Pseudo-LiDAR 3D Road-Plane Endpoint
# -------------------------------------------------------------
@app.post("/lidar-scan")
async def lidar_road_scan(
    file: UploadFile = File(...),
    depth_file: Optional[UploadFile] = File(None),
    export_ply: bool = False,
):
    """
    Hybrid LiDAR / Pseudo-LiDAR 3D Road-Plane scan:
      - Ingests optional real LiDAR depth (`depth_file`: 16-bit PNG / .npy / .ply / .pcd)
      - Otherwise runs Depth Anything V2 Small (Pseudo-LiDAR) + RANSAC road-plane fitting
      - Returns color-coded LiDAR overlay, residual map, geometric features, JSON point sample,
        and optional ASCII `.ply` export.
    """
    from road_lidar_plane import HybridRoadLiDARPlane

    t0 = time.perf_counter()
    contents = await file.read()
    pil_img = _validate_and_open_image(file, contents)
    rgb = np.array(pil_img)
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    road_mask, _, _, _ = pipeline._estimate_road_roi_mask(bgr, pil_img)

    depth_bytes = await depth_file.read() if depth_file is not None else None
    depth_fname = (depth_file.filename or "") if depth_file is not None else ""

    lidar_res = pipeline.lidar_plane.analyze(
        img_rgb=rgb,
        road_mask=road_mask,
        depth_source=depth_bytes,
        depth_filename=depth_fname,
        max_export_points=800,
    )
    _, ov_buf = cv2.imencode(".jpg", lidar_res["lidar_overlay_bgr"], [int(cv2.IMWRITE_JPEG_QUALITY), 84])
    _, res_buf = cv2.imencode(".jpg", lidar_res["residual_vis_bgr"], [int(cv2.IMWRITE_JPEG_QUALITY), 84])

    payload = {
        "filename": file.filename,
        "depth_source": lidar_res["depth_source"],
        "depth_backend": lidar_res["depth_backend"],
        "plane_equation": lidar_res["plane_equation"],
        "geometric_features": lidar_res["geometric_features"],
        "lidar_overlay": f"data:image/jpeg;base64,{base64.b64encode(ov_buf).decode('utf-8')}",
        "lidar_residual_map": f"data:image/jpeg;base64,{base64.b64encode(res_buf).decode('utf-8')}",
        "point_cloud_sample": lidar_res["point_cloud_sample"],
        "timing_ms": lidar_res["timing_ms"],
        "api_response_time_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
    if export_ply:
        payload["ply_ascii"] = HybridRoadLiDARPlane.export_ascii_ply(lidar_res["point_cloud_sample"])
    return payload


@app.post("/lidar-stream-frame")
async def lidar_stream_frame(
    file: UploadFile = File(...),
    heading_deg: float = 0.0,
    steer_bias: float = 0.0,
    road_only_view: bool = True,
):
    """
    Real-time Live Video LiDAR Road Scanner frame endpoint (Zero YOLO).
    Optimized for continuous camera / video streaming:
      - Stage 0 Cityscapes road corridor isolation + Road-vs-Non-Road & Anti-Photobombing gate
      - When `road_only_view=True`, masks out ALL non-road pixels (people, vehicles, sky, buildings)
        so only the isolated road surface is visible and analyzed.
      - Hybrid LiDAR 3D road-plane RANSAC + local depth dip & fracture coloring inside the road
      - Forward direction trajectory lane lines projected along the road corridor
      - Compact 240x150 depth/damage heatmap for the HUD corner minimap rectangle
    """
    t0 = time.perf_counter()
    contents = await file.read()
    pil_img = _validate_and_open_image(file, contents)
    # Resize stream frame to 480w for fast CPU real-time throughput
    orig_w, orig_h = pil_img.size
    if orig_w > 480:
        scale = 480.0 / orig_w
        pil_img = pil_img.resize((480, max(180, int(orig_h * scale))), Image.BILINEAR)

    rgb = np.array(pil_img)
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    h, w = bgr.shape[:2]

    # 1. Stage 0 road surface mask + semantic stats + Road/Photobombing Gate
    road_mask, _, obstacle_mask, ignored_objects, stage0_stats = pipeline._estimate_road_roi_mask_with_stats(bgr, pil_img)
    road_pct = round(float(np.mean(road_mask > 0)) * 100.0, 1)
    suitability = pipeline.check_suitability(pil_img)
    gate = evaluate_road_and_photobomb_gate(
        bgr=bgr,
        road_mask=road_mask,
        obstacle_mask=obstacle_mask,
        ignored_objects=ignored_objects,
        stage0_stats=stage0_stats,
        suitability=suitability,
        min_road_pct=10.0,
    )

    if not gate["is_road"]:
        # Strict dark isolation canvas: no non-road objects/photobombers shown or analyzed
        vis_rej = np.full_like(bgr, (10, 12, 16), dtype=np.uint8)
        banner = "PHOTOBOMBING BLOCKED" if gate["photobomb_blocked"] else "NO ROAD DETECTED"
        sub = "Move people out of frame & point at road" if gate["photobomb_blocked"] else "Point camera strictly at road pavement"
        cv2.rectangle(vis_rej, (14, h // 2 - 42), (w - 14, h // 2 + 42), (24, 16, 18), -1)
        cv2.rectangle(vis_rej, (14, h // 2 - 42), (w - 14, h // 2 + 42), (45, 45, 240), 2)
        cv2.putText(vis_rej, banner, (28, h // 2 - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (80, 80, 255), 2, cv2.LINE_AA)
        cv2.putText(vis_rej, sub, (28, h // 2 + 22), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (220, 220, 220), 1, cv2.LINE_AA)
        _, ov_buf = cv2.imencode(".jpg", vis_rej, [int(cv2.IMWRITE_JPEG_QUALITY), 76])
        hm_blank = cv2.resize(vis_rej, (240, 150), interpolation=cv2.INTER_AREA)
        _, hm_buf = cv2.imencode(".jpg", hm_blank, [int(cv2.IMWRITE_JPEG_QUALITY), 76])
        return {
            "status": "rejected",
            "is_road": False,
            "gate_status": gate["gate_status"],
            "photobomb_blocked": gate["photobomb_blocked"],
            "photobomb_masked": False,
            "road_only_view": road_only_view,
            "rejection_reason": gate["rejection_reason"],
            "overlay_frame": f"data:image/jpeg;base64,{base64.b64encode(ov_buf).decode('utf-8')}",
            "heatmap_mini": f"data:image/jpeg;base64,{base64.b64encode(hm_buf).decode('utf-8')}",
            "pci_score": 0,
            "condition": "Invalid",
            "severity": "None",
            "road_surface_pct": road_pct,
            "ignored_objects": ignored_objects,
            "geometric_features": {
                "max_depression_depth_m": 0.0,
                "total_3d_distress_pct": 0.0,
                "crack_length_cm": 0.0,
                "crack_mean_width_mm": 0.0,
                "pothole_count": 0,
            },
            "heading_deg": round(float(heading_deg), 1),
            "processing_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    # 1B. Fast 6-class MobileNetV3 clean-road gate (~12ms) to prevent grainy clean asphalt false positives
    intact_road_prob = 0.0
    if getattr(pipeline, "defect_cnn_6class_loaded", False):
        import torchvision.transforms.functional as TF
        pil_6 = pil_img.resize((pipeline.defect_cnn_6class_img_size, pipeline.defect_cnn_6class_img_size), Image.BILINEAR)
        t6 = TF.to_tensor(pil_6)
        t6 = TF.normalize(t6, mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]).unsqueeze(0).to(pipeline.device)
        six_info = pipeline.defect_cnn_6class.predict_dict(t6)[0]
        probs6 = six_info.get("probabilities", {})
        intact_road_prob = float(probs6.get("clean_road", 0.0) + probs6.get("fresh_road", 0.0) + probs6.get("plain_road", 0.0))

    # 2. Hybrid LiDAR 3D depth + RANSAC road plane + local depressions/fractures
    lidar_res = pipeline.lidar_plane.analyze(
        img_rgb=rgb,
        road_mask=road_mask,
        max_export_points=120,
    )
    geom = dict(lidar_res["geometric_features"])
    pot_mask = (lidar_res["pothole_3d_mask"] > 0) & (road_mask > 0)
    wear_mask = (lidar_res["minor_wear_mask"] > 0) & (road_mask > 0)

    # Gate out grainy clean asphalt texture when Stage 1C strongly confirms intact clean road
    if intact_road_prob >= 0.58:
        pot_mask[:] = False
        wear_mask[:] = False
        geom["depression_area_pct"] = 0.0
        geom["total_3d_distress_pct"] = 0.0
        geom["max_depression_depth"] = 0.0
        geom["max_depression_depth_m"] = 0.0

    # 2B. Exact OpenCV crack skeletonization & pothole contour geometry on road-isolated masks
    crack_geom = analyze_cracks(wear_mask.astype(np.uint8), pixels_per_cm=10.0)
    pot_geom = analyze_potholes(pot_mask.astype(np.uint8), pixels_per_cm=10.0, min_area_px=20)
    geom["crack_length_cm"] = crack_geom["crack_length_cm"]
    geom["crack_mean_width_mm"] = crack_geom["mean_width_mm"]
    geom["pothole_count"] = pot_geom["pothole_count"]
    geom["pothole_total_area_cm2"] = pot_geom["pothole_total_area_cm2"]

    # 3. Render main HUD frame: strict road-only view (masks out people/vehicles/background when road_only_view=True)
    roi = road_mask > 0
    if road_only_view:
        vis = np.full_like(bgr, (8, 10, 14), dtype=np.uint8)
        if roi.any():
            vis[roi] = bgr[roi]
    else:
        vis = bgr.copy()

    if roi.any():
        wash = vis.copy()
        wash[roi] = (60, 175, 75)         # soft green = clear drivable road plane
        if np.any(wear_mask):
            wash[wear_mask] = (0, 195, 255)   # yellow-orange = surface cracks / wear
        if np.any(pot_mask):
            wash[pot_mask] = (45, 45, 250)    # red = 3D pothole / depression
        vis[roi] = cv2.addWeighted(vis, 0.62, wash, 0.38, 0)[roi]
        if road_only_view:
            road_cnts, _ = cv2.findContours(roi.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            cv2.drawContours(vis, road_cnts, -1, (60, 220, 120), 2, cv2.LINE_AA)

        # Project smooth curved driving direction lane lines & center heading chevrons inside road corridor
        ys_road = np.where(roi.any(axis=1))[0]
        y_top, y_bot = int(ys_road[0]), int(ys_road[-1])
        span = max(20, y_bot - y_top)
        bias_px = float(np.clip(steer_bias, -1.0, 1.0)) * (w * 0.18)

        left_pts, right_pts, center_pts = [], [], []
        prev_span = None
        for frac in np.linspace(1.0, 0.22, 12):
            y = int(y_top + frac * span)
            xs = np.where(roi[y])[0]
            if len(xs) < 18:
                continue
            lx, rx = int(np.percentile(xs, 16)), int(np.percentile(xs, 84))
            cur_span = rx - lx
            if prev_span is not None and cur_span > prev_span * 1.15:
                mid = (lx + rx) // 2
                lx = max(0, mid - prev_span // 2)
                rx = min(w - 1, mid + prev_span // 2)
                cur_span = rx - lx
            prev_span = cur_span
            curve_shift = int(((1.0 - frac) ** 1.6) * bias_px)
            cx_lane = int(np.clip((lx + rx) // 2 + curve_shift, 0, w - 1))
            left_pts.append([int(np.clip(lx + curve_shift // 2, 0, w - 1)), y])
            right_pts.append([int(np.clip(rx + curve_shift // 2, 0, w - 1)), y])
            center_pts.append([cx_lane, y])

        left_pts.reverse()
        right_pts.reverse()
        center_pts.reverse()

        if len(left_pts) >= 3:
            cv2.polylines(vis, [np.array(left_pts, dtype=np.int32)], False, (0, 235, 255), 2, cv2.LINE_AA)
            cv2.polylines(vis, [np.array(right_pts, dtype=np.int32)], False, (0, 235, 255), 2, cv2.LINE_AA)
        if len(center_pts) >= 4:
            for k in (2, 5, 8):
                if k < len(center_pts) - 1:
                    cx_c, cy_c = center_pts[k]
                    sz = int(8 + 10 * (k / max(1, len(center_pts))))
                    chev = np.array([[cx_c - sz, cy_c + sz // 2], [cx_c, cy_c - sz // 2], [cx_c + sz, cy_c + sz // 2]], dtype=np.int32)
                    cv2.polylines(vis, [chev], False, (80, 255, 120), 2, cv2.LINE_AA)

        # Crisp LiDAR scan dots on detected depressions
        step_y, step_x = max(7, h // 36), max(7, w // 48)
        for y in range(y_top, y_bot + 1, step_y):
            for x in range(0, w, step_x):
                if pot_mask[y, x]:
                    cv2.circle(vis, (x, y), 2, (40, 40, 255), -1, cv2.LINE_AA)
                elif wear_mask[y, x]:
                    cv2.circle(vis, (x, y), 1, (0, 225, 255), -1, cv2.LINE_AA)

        # Bounding boxes around detected 3D pothole contours
        for ph in pot_geom.get("potholes", [])[:6]:
            px, py, pw, ph_h = ph["bbox_xywh"]
            cv2.rectangle(vis, (px, py), (px + pw, py + ph_h), (45, 45, 250), 2)
            cv2.putText(
                vis,
                f"Pothole {ph['equivalent_diameter_cm']:.0f}cm",
                (px, max(14, py - 4)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.42,
                (255, 255, 255),
                1,
                cv2.LINE_AA,
            )

    # 4. Fast live estimated PCI from 3D depression + fracture coverage
    dep_pct = float(geom.get("depression_area_pct", 0.0))
    distress_pct = float(geom.get("total_3d_distress_pct", 0.0))
    from engine.astm_pci import astm_deduct_value, compute_iterative_cdv, pci_to_astm_rating, pci_to_severity
    dvs = []
    if dep_pct > 0.4:
        dvs.append(astm_deduct_value("pothole", dep_pct * 1.4))
    if distress_pct > 6.0:
        dvs.append(astm_deduct_value("alligator_crack", distress_pct * 0.7))
    cdv = compute_iterative_cdv(dvs) if dvs else 0.0
    live_pci = int(round(np.clip(100.0 - cdv, 8.0, 100.0)))

    # Build vivid 3D damage heatmap for the corner rectangle (green=flat, yellow=cracks, red=3D pothole)
    heat_scalar = np.zeros((h, w), dtype=np.float32)
    if roi.any():
        heat_scalar[roi] = 0.25
        heat_scalar[wear_mask] = 0.68
        heat_scalar[pot_mask] = 0.98
        heat_scalar = cv2.GaussianBlur(heat_scalar, (9, 9), 0)
    heat_u8 = np.clip(heat_scalar * 255.0, 0, 255).astype(np.uint8)
    heat_bgr = cv2.applyColorMap(heat_u8, cv2.COLORMAP_TURBO)
    hm_canvas = np.full_like(bgr, (8, 10, 14), dtype=np.uint8) if road_only_view else (bgr.astype(np.float32) * 0.25).astype(np.uint8)
    if roi.any():
        hm_canvas[roi] = cv2.addWeighted(bgr, 0.28, heat_bgr, 0.72, 0)[roi]

    # Encode main overlay + compact corner heatmap
    _, ov_buf = cv2.imencode(".jpg", vis, [int(cv2.IMWRITE_JPEG_QUALITY), 76])
    hm_mini = cv2.resize(hm_canvas, (240, 150), interpolation=cv2.INTER_AREA)
    _, hm_buf = cv2.imencode(".jpg", hm_mini, [int(cv2.IMWRITE_JPEG_QUALITY), 76])

    geom_json = {}
    for k, v in geom.items():
        if str(k).startswith("_") or isinstance(v, np.ndarray):
            continue
        if isinstance(v, (np.floating, np.integer)):
            geom_json[k] = v.item()
        else:
            geom_json[k] = v

    return {
        "status": "ok",
        "is_road": True,
        "gate_status": gate["gate_status"],
        "photobomb_blocked": False,
        "photobomb_masked": gate["photobomb_masked"],
        "road_only_view": road_only_view,
        "rejection_reason": None,
        "overlay_frame": f"data:image/jpeg;base64,{base64.b64encode(ov_buf).decode('utf-8')}",
        "heatmap_mini": f"data:image/jpeg;base64,{base64.b64encode(hm_buf).decode('utf-8')}",
        "pci_score": live_pci,
        "condition": pci_to_astm_rating(live_pci),
        "severity": pci_to_severity(live_pci),
        "road_surface_pct": road_pct,
        "ignored_objects": ignored_objects,
        "geometric_features": geom_json,
        "heading_deg": round(float(heading_deg), 1),
        "processing_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


# -------------------------------------------------------------
# 6. Complete End-to-End Analysis (Used by Laravel Dashboard)
# -------------------------------------------------------------
@app.post("/analyze")
async def analyze_road(
    file: UploadFile = File(...),
    depth_file: Optional[UploadFile] = File(None),
):
    """
    Unified 8-step pipeline execution:
      1. Image Ingestion
      2. Custom CNN Suitability Check
      3. Custom CNN Pavement Type
      4. Faster R-CNN Defect Detection
      5. Custom U-Net Damage Segmentation
      6. Physical/Pixel Measurements
      7. ASTM D6433 Standards PCI Score
      8. Visual Overlay Synthesis
    """
    try:
        contents = await file.read()
        filename = (file.filename or "").lower()
        content_type = (file.content_type or "").lower()
        is_video = any(filename.endswith(ext) for ext in ['.mp4', '.mov', '.avi', '.webm', '.mkv', '.3gp']) or 'video' in content_type

        if is_video:
            suffix = os.path.splitext(filename)[1] or ".mp4"
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(contents)
                tmp_path = tmp.name

            try:
                cap = cv2.VideoCapture(tmp_path)
                total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
                sample_indices = sorted({
                    max(0, min(total_frames - 1, int(total_frames * frac)))
                    for frac in (0.2, 0.5, 0.8)
                })

                frame_results = []
                visited_frames = set()
                for idx in sample_indices:
                    if idx in visited_frames:
                        continue
                    visited_frames.add(idx)
                    cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                    ret, frame = cap.read()
                    if ret and frame is not None:
                        rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                        res = pipeline.analyze_image(Image.fromarray(rgb_frame))
                        res["sampled_frame_index"] = idx
                        frame_results.append(res)
                cap.release()

                if not frame_results:
                    raise ValueError("Could not extract valid frames from video.")

                worst = min(frame_results, key=lambda x: x["pci_score"])
                worst["media_type"] = "video"
                return worst
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass
        else:
            t_req = time.perf_counter()
            pil_valid = _validate_and_open_image(file, contents)
            depth_bytes = await depth_file.read() if depth_file is not None else None
            depth_fname = (depth_file.filename or "") if depth_file is not None else ""
            result = pipeline.analyze_image(pil_valid, depth_source=depth_bytes, depth_filename=depth_fname)
            result["media_type"] = "photo"
            result["api_response_time_ms"] = round((time.perf_counter() - t_req) * 1000.0, 2)
            return result

    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] Road Analysis Exception: {e}")
        return {
            "status": "error",
            "condition": "Invalid",
            "pci_score": 0,
            "severity": "None",
            "recommended_action": f"Computer vision analysis error: {str(e)}",
            "detections": [],
            "total_defects": 0
        }

# -------------------------------------------------------------
# 7. AI Chat Assistant
# -------------------------------------------------------------
class ChatRequest(BaseModel):
    query: str
    context: str

@app.post("/chat")
async def chat_assistant(request: ChatRequest):
    q = request.query.lower()
    if "pci" in q or "astm" in q:
        return {"response": "The Pavement Condition Index (PCI) is evaluated using ASTM D6433 standard deduct-curve methodology. A score of 85-100 indicates Good pavement, 55-69 indicates Fair requiring localized patching, and under 25 indicates Critical structural failure requiring immediate municipal reconstruction."}
    elif "faster r-cnn" in q or "detection" in q:
        return {"response": "Faster R-CNN detects localized road distress using a Region Proposal Network (RPN) and RoIAlign classification head to accurately identify potholes and cracks with bounding coordinates."}
    elif "u-net" in q or "segmentation" in q:
        return {"response": "Custom U-Net performs pixel-level semantic segmentation using encoder downsampling and decoder skip connections to outline the exact irregular boundaries of pothole cavities and crack fissures."}
    elif "custom cnn" in q or "suitability" in q:
        return {"response": "The Custom Road CNN validates image suitability, filtering out blurry or non-road photographs before passing sharp pavement imagery to the detection and segmentation stages."}
    else:
        return {"response": "RoadHealth AI Assistant: Pavement monitoring powered by Custom CNN classification, Faster R-CNN defect detection, and U-Net pixel-level damage segmentation under ASTM D6433 standards."}

if __name__ == "__main__":
    uvicorn.run("main:app", host="127.0.0.1", port=8001, reload=True)
