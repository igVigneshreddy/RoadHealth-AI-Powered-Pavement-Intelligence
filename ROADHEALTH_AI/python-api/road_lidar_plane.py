"""
RoadHealth AI — Hybrid LiDAR / Pseudo-LiDAR 3D Road-Plane Module (Zero YOLO).

Provides:
  1. Dual Depth Source:
     - Real LiDAR ingestion: 16-bit depth PNG, `.npy`, ASCII/binary `.ply`, or `.pcd`
       aligned directly with the RGB frame.
     - Pseudo-LiDAR fallback: frozen lightweight PyTorch monocular depth model
       (`depth-anything/Depth-Anything-V2-Small-hf`, ~24M params, cached locally on CPU/GPU)
       with deterministic gradient-perspective fallback if offline.
  2. 3D Back-Projection & Vectorized RANSAC Road-Plane Fitting:
     - Projects Stage 0 road-mask pixels into camera-frame 3D point cloud `(X, Y, Z)` using
       approximate pinhole intrinsics `(fx, fy, cx, cy)`.
     - Fits ground plane `aX + bY + cZ + d = 0` (`||(a,b,c)|| = 1`) via RANSAC so potholes
       and debris do not skew the reference plane.
     - Computes signed orthogonal height-deviation (`plane_residual`):
         ~0.0 = flat/clear road, negative dip = pothole/cavity depression.
  3. Geometric Feature Extraction & Stage 2/3 Flat-Shadow Suppression Filter.
  4. LiDAR-Style 3D Point-Cloud & Ground-Grid Overlay Renderer + JSON / ASCII `.ply` export.
"""

from __future__ import annotations

import io
import os
import struct
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import cv2
import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image


class HybridRoadLiDARPlane:
    """
    Hybrid LiDAR / Pseudo-LiDAR 3D Road-Plane Analyzer (Pure PyTorch + NumPy + OpenCV).
    """

    def __init__(
        self,
        model_id: str = "depth-anything/Depth-Anything-V2-Small-hf",
        device: str = "cpu",
        input_size: Tuple[int, int] = (224, 224),
        focal_length_scale: float = 0.85,
        ransac_iters: int = 80,
        inlier_threshold: float = 0.035,
        depression_threshold: float = -0.045,
        enable_monocular_depth: bool = True,
    ) -> None:
        self.model_id = model_id
        self.device = torch.device(device)
        self.input_size = input_size
        self.focal_length_scale = float(focal_length_scale)
        self.ransac_iters = int(ransac_iters)
        self.inlier_threshold = float(inlier_threshold)
        self.depression_threshold = float(depression_threshold)

        self.depth_model = None
        self.depth_loaded = False
        self.depth_backend = "geometric_fallback"
        self.load_error: Optional[str] = None
        self._mean = torch.tensor([0.485, 0.456, 0.406], dtype=torch.float32).view(1, 3, 1, 1)
        self._std = torch.tensor([0.229, 0.224, 0.225], dtype=torch.float32).view(1, 3, 1, 1)

        if enable_monocular_depth and os.getenv("ROADHEALTH_DISABLE_DEPTH_MODEL", "0") != "1":
            self._load_depth_model()

    def _load_depth_model(self) -> None:
        try:
            from transformers import AutoModelForDepthEstimation

            self.depth_model = AutoModelForDepthEstimation.from_pretrained(self.model_id)
            self.depth_model.to(self.device)
            self.depth_model.eval()
            for p in self.depth_model.parameters():
                p.requires_grad = False
            self.depth_loaded = True
            self.depth_backend = self.model_id
        except Exception as exc:
            self.depth_model = None
            self.depth_loaded = False
            self.load_error = str(exc)
            self.depth_backend = "geometric_fallback"

    # ------------------------------------------------------------------
    # 1. Dual Depth Source (Real LiDAR + Pseudo-LiDAR)
    # ------------------------------------------------------------------
    @staticmethod
    def load_real_lidar_depth(
        depth_source: Union[bytes, str, Path, np.ndarray],
        target_hw: Tuple[int, int],
        filename: str = "",
    ) -> Tuple[np.ndarray, Optional[np.ndarray]]:
        """
        Ingest real LiDAR depth data aligned to `(H, W)`:
          - `np.ndarray`: 2D float/uint16 depth map (meters or millimeters)
          - 16-bit depth PNG (millimeters -> meters via /1000.0)
          - `.npy` depth array
          - `.ply` or `.pcd` ASCII point cloud (projected to depth map + raw XYZ points)

        Returns:
            (depth_map_meters_float32, optional_raw_xyz_Nx3)
        """
        h, w = target_hw
        if isinstance(depth_source, np.ndarray):
            arr = depth_source.astype(np.float32)
            if arr.max() > 100.0:  # likely millimeters (uint16)
                arr = arr / 1000.0
            if arr.shape[:2] != (h, w):
                arr = cv2.resize(arr, (w, h), interpolation=cv2.INTER_NEAREST)
            return np.clip(arr, 0.05, 80.0), None

        ext = Path(filename).suffix.lower() if filename else (Path(depth_source).suffix.lower() if isinstance(depth_source, (str, Path)) else "")
        raw_bytes = depth_source if isinstance(depth_source, (bytes, bytearray)) else Path(depth_source).read_bytes()

        if ext == ".npy":
            arr = np.load(io.BytesIO(raw_bytes)).astype(np.float32)
            if arr.max() > 100.0:
                arr = arr / 1000.0
            if arr.shape[:2] != (h, w):
                arr = cv2.resize(arr, (w, h), interpolation=cv2.INTER_NEAREST)
            return np.clip(arr, 0.05, 80.0), None

        if ext in (".ply", ".pcd"):
            xyz = HybridRoadLiDARPlane._parse_point_cloud_bytes(raw_bytes, ext)
            depth_map = HybridRoadLiDARPlane._project_xyz_to_depth(xyz, (h, w))
            return depth_map, xyz

        # Default: 16-bit or 8-bit depth PNG/TIFF
        buf = np.frombuffer(raw_bytes, dtype=np.uint8)
        img = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
        if img is None:
            raise ValueError(f"Could not decode LiDAR depth input ({filename or 'bytes'}).")
        if img.ndim == 3:
            img = img[:, :, 0]
        arr = img.astype(np.float32)
        if img.dtype == np.uint16 or arr.max() > 255.0:
            arr = arr / 1000.0  # mm -> meters
        else:
            # 8-bit normalized depth -> approximate [0.5m, 15.0m]
            arr = 0.5 + (arr / 255.0) * 14.5
        if arr.shape[:2] != (h, w):
            arr = cv2.resize(arr, (w, h), interpolation=cv2.INTER_NEAREST)
        return np.clip(arr, 0.05, 80.0), None

    @staticmethod
    def _parse_point_cloud_bytes(raw_bytes: bytes, ext: str) -> np.ndarray:
        """Parse ASCII `.ply` or `.pcd` point clouds into `(N, 3)` float32 XYZ array."""
        lines = raw_bytes.decode("utf-8", errors="ignore").splitlines()
        pts: List[List[float]] = []
        in_data = False
        for line in lines:
            s = line.strip()
            if not s:
                continue
            if not in_data:
                if s.lower() == "end_header" or s.lower().startswith("data ascii"):
                    in_data = True
                continue
            parts = s.split()
            if len(parts) >= 3:
                try:
                    pts.append([float(parts[0]), float(parts[1]), float(parts[2])])
                except ValueError:
                    continue
        if not pts:
            raise ValueError(f"No valid 3D points found in {ext} file.")
        return np.asarray(pts, dtype=np.float32)

    @staticmethod
    def _project_xyz_to_depth(xyz: np.ndarray, target_hw: Tuple[int, int]) -> np.ndarray:
        """Project camera-frame `(X, Y, Z)` point cloud onto an `(H, W)` depth map."""
        h, w = target_hw
        fx = fy = 0.85 * float(max(h, w))
        cx, cy = w * 0.5, h * 0.5
        z = np.clip(xyz[:, 2], 0.1, 80.0)
        u = np.round((xyz[:, 0] * fx / z) + cx).astype(np.int32)
        v = np.round((xyz[:, 1] * fy / z) + cy).astype(np.int32)
        valid = (u >= 0) & (u < w) & (v >= 0) & (v < h)
        depth = np.zeros((h, w), dtype=np.float32)
        depth[v[valid], u[valid]] = z[valid]
        if np.any(depth == 0) and np.any(depth > 0):
            # Nearest fill sparse holes
            nz_mask = (depth == 0).astype(np.uint8)
            depth_norm = cv2.inpaint(
                np.clip(depth * 10.0, 0, 255).astype(np.uint8), nz_mask, 3, cv2.INPAINT_TELEA
            ).astype(np.float32) / 10.0
            depth = np.where(depth > 0, depth, np.clip(depth_norm, 0.2, 50.0))
        return np.clip(depth, 0.05, 80.0)

    @torch.inference_mode()
    def estimate_monocular_depth(self, img_rgb: np.ndarray) -> Tuple[np.ndarray, float]:
        """
        Run frozen Depth Anything V2 Small (or fallback) to produce a metric-like
        pseudo-depth map in meters `[1.0, 25.0]` at original `(H, W)`.
        """
        t0 = time.perf_counter()
        h, w = img_rgb.shape[:2]

        if self.depth_loaded and self.depth_model is not None:
            in_h, in_w = self.input_size
            resized = cv2.resize(img_rgb, (in_w, in_h), interpolation=cv2.INTER_AREA)
            t = torch.from_numpy(resized.transpose(2, 0, 1)).float().unsqueeze(0) / 255.0
            t = ((t - self._mean) / self._std).to(self.device)
            pred = self.depth_model(pixel_values=t).predicted_depth  # (1, h', w') relative inverse depth
            pred_up = F.interpolate(
                pred.unsqueeze(1), size=(h, w), mode="bilinear", align_corners=False
            ).squeeze().cpu().numpy().astype(np.float32)

            # Depth Anything V2 outputs relative disparity (higher = closer). Convert smoothly to pseudo-meters.
            p_min, p_max = float(np.percentile(pred_up, 2)), float(np.percentile(pred_up, 98))
            norm_disp = np.clip((pred_up - p_min) / max(1e-5, p_max - p_min), 0.0, 1.0)
            depth_m = 1.5 + (1.0 - norm_disp) * 18.5  # [1.5m near .. 20.0m far]
            return depth_m.astype(np.float32), (time.perf_counter() - t0) * 1000.0

        # Deterministic perspective + photometric fallback if depth model is disabled/offline
        ys = np.linspace(1.0, 0.0, h, dtype=np.float32)[:, None]
        base_depth = 1.8 + (ys ** 1.4) * 16.0
        depth_m = np.repeat(base_depth, w, axis=1)
        return depth_m.astype(np.float32), (time.perf_counter() - t0) * 1000.0

    # ------------------------------------------------------------------
    # 2. 3D Back-Projection & RANSAC Road-Plane Fitting
    # ------------------------------------------------------------------
    def backproject_road_points(
        self,
        depth_m: np.ndarray,
        road_mask: np.ndarray,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, Dict[str, float]]:
        """
        Back-project `(u, v, Z)` inside `road_mask` into camera-frame 3D `(X, Y, Z)`:
          - X: right, Y: down, Z: forward (standard OpenCV pinhole camera frame)
        """
        h, w = depth_m.shape[:2]
        fx = fy = self.focal_length_scale * float(max(h, w))
        cx, cy = w * 0.5, h * 0.5
        intrinsics = {"fx": round(fx, 2), "fy": round(fy, 2), "cx": round(cx, 2), "cy": round(cy, 2)}

        vs, us = np.where(road_mask > 0)
        if len(us) == 0:
            return np.zeros((0, 3), dtype=np.float32), us, vs, intrinsics

        z = depth_m[vs, us].astype(np.float32)
        x = ((us.astype(np.float32) - cx) * z) / fx
        y = ((vs.astype(np.float32) - cy) * z) / fy
        xyz = np.stack([x, y, z], axis=1)
        return xyz, us, vs, intrinsics

    def fit_ransac_road_plane(
        self,
        xyz: np.ndarray,
        seed: int = 42,
    ) -> Tuple[np.ndarray, float]:
        """
        Fit 3D ground plane `n · P + d = 0` (`||n|| = 1`, `n_y < 0` pointing upward in camera frame)
        using vectorized NumPy RANSAC so potholes/debris do not skew the flat road plane.

        Returns:
            (plane_params [a, b, c, d], inlier_ratio)
        """
        n_pts = len(xyz)
        if n_pts < 12:
            return np.array([0.0, -1.0, 0.0, 0.0], dtype=np.float32), 0.0

        rng = np.random.default_rng(seed)
        # Subsample for fast CPU RANSAC (<15ms)
        sample_xyz = xyz[rng.choice(n_pts, size=min(n_pts, 4096), replace=False)]
        m = len(sample_xyz)

        best_inliers = -1
        best_plane = np.array([0.0, -1.0, 0.0, 0.0], dtype=np.float32)
        best_mask = None

        # Adaptive inlier threshold proportional to scene depth scale
        z_med = float(np.median(sample_xyz[:, 2]))
        thr = max(self.inlier_threshold, 0.012 * z_med)

        for _ in range(self.ransac_iters):
            idx = rng.choice(m, size=3, replace=False)
            p0, p1, p2 = sample_xyz[idx[0]], sample_xyz[idx[1]], sample_xyz[idx[2]]
            normal = np.cross(p1 - p0, p2 - p0)
            norm_len = float(np.linalg.norm(normal))
            if norm_len < 1e-6:
                continue
            normal = normal / norm_len
            # Orient normal upward (-Y in OpenCV camera frame) so depressions have NEGATIVE signed distance
            if normal[1] > 0:
                normal = -normal
            d = -float(np.dot(normal, p0))
            dists = np.abs(sample_xyz @ normal + d)
            mask = dists <= thr
            cnt = int(mask.sum())
            if cnt > best_inliers:
                best_inliers = cnt
                best_plane = np.array([normal[0], normal[1], normal[2], d], dtype=np.float32)
                best_mask = mask

        # Refine plane via SVD least-squares on the consensus inlier set
        if best_mask is not None and int(best_mask.sum()) >= 10:
            inlier_pts = sample_xyz[best_mask]
            centroid = inlier_pts.mean(axis=0)
            _, _, vh = np.linalg.svd(inlier_pts - centroid, full_matrices=False)
            normal = vh[-1]
            normal = normal / max(1e-6, float(np.linalg.norm(normal)))
            if normal[1] > 0:
                normal = -normal
            d = -float(np.dot(normal, centroid))
            best_plane = np.array([normal[0], normal[1], normal[2], d], dtype=np.float32)
            inlier_ratio = float(best_mask.sum()) / float(m)
        else:
            inlier_ratio = max(0.0, best_inliers / float(max(1, m)))

        return best_plane, round(inlier_ratio, 4)

    # ------------------------------------------------------------------
    # 3. Full Analysis, Residual Map & Geometric Features
    # ------------------------------------------------------------------
    def analyze(
        self,
        img_rgb: np.ndarray,
        road_mask: np.ndarray,
        depth_source: Optional[Union[bytes, str, Path, np.ndarray]] = None,
        depth_filename: str = "",
        max_export_points: int = 800,
    ) -> Dict[str, Any]:
        """
        Run the complete Hybrid LiDAR / Pseudo-LiDAR 3D road-plane pipeline.

        Returns dict containing:
          - `depth_source`: `"real_lidar"` or `"pseudo_lidar"`
          - `depth_map`: `(H, W)` float32 meters
          - `plane_residual`: `(H, W)` float32 signed orthogonal height deviation (negative = depression)
          - `plane_residual_norm`: `(H, W)` float32 normalized to `[-1, 1]` for 4-channel RGB-D CNN input
          - `plane_equation`: `[a, b, c, d]`
          - `geometric_features`: max_depression_depth, mean_roughness_std, depression_area_pct, inlier_ratio
          - `lidar_overlay_bgr`: `(H, W, 3)` uint8 LiDAR-style point-cloud + ground-grid visual
          - `residual_vis_bgr`: `(H, W, 3)` uint8 color-coded RANSAC residual map
          - `point_cloud_sample`: list of `{x, y, z, r, g, b, severity_color, residual}` dicts
          - `timing_ms`: depth_ms, ransac_ms, total_ms
        """
        t0 = time.perf_counter()
        h, w = img_rgb.shape[:2]
        roi = (road_mask > 0).astype(np.uint8)

        # Step 1: Acquire depth map (Real LiDAR or Pseudo-LiDAR)
        if depth_source is not None:
            t_d = time.perf_counter()
            depth_m, _ = self.load_real_lidar_depth(depth_source, (h, w), filename=depth_filename)
            depth_ms = (time.perf_counter() - t_d) * 1000.0
            source_kind = "real_lidar"
        else:
            depth_m, depth_ms = self.estimate_monocular_depth(img_rgb)
            source_kind = "pseudo_lidar"

        # Step 2: Back-project road pixels to 3D point cloud & fit RANSAC road plane
        t_r = time.perf_counter()
        xyz, us, vs, intrinsics = self.backproject_road_points(depth_m, roi)
        plane, inlier_ratio = self.fit_ransac_road_plane(xyz)

        plane_residual = np.zeros((h, w), dtype=np.float32)
        if len(xyz) > 0:
            signed_dist = (xyz @ plane[:3]) + plane[3]  # negative = below plane (pothole/depression)
            # Remove tiny global median bias so flat road centers cleanly at 0.0
            signed_dist = signed_dist - float(np.median(signed_dist))
            plane_residual[vs, us] = signed_dist.astype(np.float32)
        ransac_ms = (time.perf_counter() - t_r) * 1000.0

        # Step 3: Geometric features + local 3D depth-discontinuity & surface-fracture distress masks
        road_vals = plane_residual[roi > 0]
        if road_vals.size > 0:
            max_dep = float(max(0.0, -float(np.percentile(road_vals, 1))))
            mean_rough = float(np.std(road_vals))

            if source_kind == "real_lidar":
                dep_thr = self.depression_threshold
                pothole_3d_mask = ((plane_residual < dep_thr) & (roi > 0)).astype(np.uint8)
                minor_wear_mask = ((plane_residual < (dep_thr * 0.45)) & (plane_residual >= dep_thr) & (roi > 0)).astype(np.uint8)
            else:
                # For monocular Pseudo-LiDAR: perspective curvature skews global std, so combine:
                # (a) Local high-pass 3D depth dip (depth_m - local smooth road surface) -> macro depressions/potholes
                # (b) Multi-scale LAB black-hat fracture/slab-edge density -> shattered/alligator/cracked pavement
                k_d = max(15, (min(h, w) // 14) | 1)
                smooth_depth = cv2.GaussianBlur(depth_m, (k_d, k_d), 0)
                local_dip = (depth_m - smooth_depth)  # positive where surface dips deeper than local surroundings
                local_dip_road = local_dip[roi > 0]
                dip_std = float(np.std(local_dip_road)) if local_dip_road.size > 0 else 0.05
                # Store local high-pass depression into signed residual for accurate visual coloring
                signed_local = -local_dip  # negative = depression (consistent with RANSAC convention)

                lab_l = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2LAB)[:, :, 0]
                clahe_l = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8)).apply(lab_l)
                k_bh = max(9, (min(h, w) // 36) | 1)
                bh = cv2.morphologyEx(clahe_l, cv2.MORPH_BLACKHAT, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_bh, k_bh)))
                # Fracture density map (smoothed density of dark crack/slab-break grooves)
                raw_grooves = ((bh >= 26) & (roi > 0)).astype(np.float32)
                k_dens = max(15, (min(h, w) // 18) | 1)
                fracture_density = cv2.GaussianBlur(raw_grooves, (k_dens, k_dens), 0)

                # Deep 3D depression / pothole mask: strong local depth dip OR deep dark cavity with groove surround
                deep_dip_mask = (local_dip > max(0.06, 1.45 * dip_std)) & (roi > 0)
                dark_cavity_mask = (bh >= 42) & (fracture_density >= 0.14) & (roi > 0)
                pothole_3d_mask = (deep_dip_mask | dark_cavity_mask).astype(np.uint8)
                # Clean tiny isolated noise dots
                pothole_3d_mask = cv2.morphologyEx(pothole_3d_mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
                pothole_3d_mask = cv2.morphologyEx(pothole_3d_mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
                pothole_3d_mask = (pothole_3d_mask > 0).astype(np.uint8) & roi

                # Fractured / cracked / broken-slab surface mask (orange/yellow): dense interconnected fractures
                minor_wear_mask = ((fracture_density >= 0.22) & (pothole_3d_mask == 0) & (roi > 0)).astype(np.uint8)
                minor_wear_mask = cv2.morphologyEx(minor_wear_mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
                minor_wear_mask = (minor_wear_mask > 0).astype(np.uint8) & (1 - pothole_3d_mask) & roi

                # Blend signed local depression into plane_residual for sharper residual visualization
                dep_thr = -max(0.045, 1.35 * dip_std)
                plane_residual = np.where(roi > 0, 0.55 * signed_local + 0.45 * plane_residual, 0.0).astype(np.float32)
                road_vals = plane_residual[roi > 0]

            dep_pct = float(np.mean(pothole_3d_mask[roi > 0] > 0) * 100.0)
            fracture_pct = float(np.mean((pothole_3d_mask[roi > 0] > 0) | (minor_wear_mask[roi > 0] > 0)) * 100.0)
        else:
            dep_thr = self.depression_threshold
            max_dep, mean_rough, dep_pct, fracture_pct = 0.0, 0.0, 0.0, 0.0
            pothole_3d_mask = np.zeros((h, w), dtype=np.uint8)
            minor_wear_mask = np.zeros((h, w), dtype=np.uint8)

        # Normalized residual in [-1, 1] for 4-channel RGB-D CNN channel 3
        scale = max(0.10, float(np.percentile(np.abs(road_vals), 98))) if road_vals.size > 0 else 0.10
        plane_residual_norm = np.clip(plane_residual / scale, -1.0, 1.0).astype(np.float32)

        # Step 4: Render LiDAR-style 3D point-cloud + ground-grid overlay & residual visualization
        bgr = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2BGR)
        lidar_overlay_bgr = self.render_lidar_overlay(bgr, roi, plane_residual, dep_thr, pothole_3d_mask, minor_wear_mask)
        residual_vis_bgr = self.render_residual_heatmap(bgr, roi, plane_residual, scale)

        # Step 5: Lightweight interactive JSON point-cloud sample
        pc_sample = self.sample_point_cloud_json(
            img_rgb, xyz, us, vs, plane_residual, dep_thr, max_points=max_export_points
        )

        total_ms = (time.perf_counter() - t0) * 1000.0
        return {
            "depth_source": source_kind,
            "depth_backend": "real_lidar_sensor" if source_kind == "real_lidar" else self.depth_backend,
            "intrinsics": intrinsics,
            "plane_equation": [round(float(v), 5) for v in plane],
            "depth_map": depth_m,
            "plane_residual": plane_residual,
            "plane_residual_norm": plane_residual_norm,
            "pothole_3d_mask": pothole_3d_mask,
            "minor_wear_mask": minor_wear_mask,
            "geometric_features": {
                "max_depression_depth_m": round(max_dep, 4),
                "mean_roughness_std_m": round(mean_rough, 4),
                "depression_area_pct": round(dep_pct, 2),
                "total_3d_distress_pct": round(fracture_pct, 2),
                "depression_threshold_m": round(float(dep_thr), 4),
                "plane_inlier_ratio": inlier_ratio,
                "road_3d_points": int(len(xyz)),
                "is_metric_calibrated": source_kind == "real_lidar",
            },
            "lidar_overlay_bgr": lidar_overlay_bgr,
            "residual_vis_bgr": residual_vis_bgr,
            "point_cloud_sample": pc_sample,
            "timing_ms": {
                "depth_ms": round(depth_ms, 1),
                "ransac_ms": round(ransac_ms, 1),
                "total_lidar_ms": round(total_ms, 1),
            },
        }

    # ------------------------------------------------------------------
    # 4. Stage 2/3 Geometric Flat-Shadow Pothole Suppression Filter
    # ------------------------------------------------------------------
    @staticmethod
    def filter_flat_shadow_potholes(
        detections: List[Dict[str, Any]],
        plane_residual: np.ndarray,
        road_mask: np.ndarray,
        min_depression_m: float = 0.018,
        high_conf_bypass: float = 0.72,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """
        Suppress low/medium-confidence false-positive `Pothole` boxes on flat shadows or tar
        patches whose 3D RANSAC road-plane height deviation is near zero.
        Always preserves high-confidence confirmed potholes (`>= high_conf_bypass`).
        """
        if not detections or plane_residual is None or plane_residual.size == 0:
            return detections, 0

        h, w = plane_residual.shape[:2]
        roi = road_mask > 0
        kept: List[Dict[str, Any]] = []
        suppressed = 0

        for det in detections:
            cls_name = str(det.get("class_name") or det.get("class") or "").lower()
            conf = float(det.get("confidence", 0.0))
            box = det.get("box") or det.get("bbox")
            if "pothole" not in cls_name or not box or len(box) != 4 or conf >= high_conf_bypass:
                kept.append(det)
                continue

            x1, y1, x2, y2 = [int(round(v)) for v in box]
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(w, x2), min(h, y2)
            if x2 <= x1 or y2 <= y1:
                kept.append(det)
                continue

            sub_res = plane_residual[y1:y2, x1:x2]
            sub_roi = roi[y1:y2, x1:x2]
            vals = sub_res[sub_roi] if sub_roi.any() else sub_res.ravel()
            if vals.size == 0:
                kept.append(det)
                continue

            # Measure deepest 5th-percentile dip inside the proposed pothole box
            box_dip = float(max(0.0, -float(np.percentile(vals, 5))))
            box_rough = float(np.std(vals))
            if box_dip < min_depression_m and box_rough < (min_depression_m * 0.75):
                suppressed += 1
                continue

            enriched = dict(det)
            enriched["lidar_depression_m"] = round(box_dip, 4)
            kept.append(enriched)

        return kept, suppressed

    # ------------------------------------------------------------------
    # 5. LiDAR Visual Overlay, Residual Map & PLY Export
    # ------------------------------------------------------------------
    @staticmethod
    def render_lidar_overlay(
        bgr: np.ndarray,
        road_mask: np.ndarray,
        plane_residual: np.ndarray,
        dep_thr: float,
        pothole_3d_mask: Optional[np.ndarray] = None,
        minor_wear_mask: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        """
        Render LiDAR-style color-coded 3D point-cloud & perspective ground-grid overlay:
          - Green  = flat clear road
          - Yellow = fractured slabs / surface cracks / wear
          - Red    = deep 3D pothole depression
        """
        h, w = bgr.shape[:2]
        vis = (bgr.astype(np.float32) * 0.65).astype(np.uint8)
        roi = road_mask > 0
        if not roi.any():
            return vis

        # Translucent color wash over damaged regions so broken pavement is immediately unmistakable
        tint = vis.copy()
        if minor_wear_mask is not None and np.any(minor_wear_mask > 0):
            tint[minor_wear_mask > 0] = (0, 195, 255)   # vivid yellow-orange for cracks/broken slabs
        if pothole_3d_mask is not None and np.any(pothole_3d_mask > 0):
            tint[pothole_3d_mask > 0] = (40, 40, 245)   # vivid red for deep depressions/potholes
        dmg_any = ((minor_wear_mask > 0) if minor_wear_mask is not None else np.zeros((h, w), dtype=bool)) | (
            (pothole_3d_mask > 0) if pothole_3d_mask is not None else np.zeros((h, w), dtype=bool)
        )
        if np.any(dmg_any):
            vis[dmg_any] = cv2.addWeighted(vis, 0.55, tint, 0.45, 0)[dmg_any]

        # Subtle perspective ground-grid lines strictly inside road_mask
        grid_layer = np.zeros_like(vis)
        ys_road = np.where(roi.any(axis=1))[0]
        y_top, y_bot = int(ys_road[0]), int(ys_road[-1])
        for y in np.linspace(y_top, y_bot, 10).astype(int):
            cv2.line(grid_layer, (0, y), (w - 1, y), (60, 140, 60), 1, cv2.LINE_AA)
        vp_x, vp_y = w // 2, max(0, y_top - int(h * 0.15))
        for x_bot in np.linspace(-int(w * 0.2), int(w * 1.2), 11).astype(int):
            cv2.line(grid_layer, (vp_x, vp_y), (x_bot, h - 1), (55, 130, 55), 1, cv2.LINE_AA)
        vis[roi] = cv2.addWeighted(vis, 1.0, grid_layer, 0.40, 0)[roi]

        # Color-coded LiDAR point-cloud dots sampled across the road surface
        step_y = max(6, h // 48)
        step_x = max(6, w // 64)
        for y in range(y_top, y_bot + 1, step_y):
            for x in range(0, w, step_x):
                if not roi[y, x]:
                    continue
                is_pot = (pothole_3d_mask is not None and pothole_3d_mask[y, x] > 0) or (float(plane_residual[y, x]) < dep_thr)
                is_wear = (minor_wear_mask is not None and minor_wear_mask[y, x] > 0) or (float(plane_residual[y, x]) < dep_thr * 0.45)
                if is_pot:
                    color = (45, 45, 255)    # Red: deep 3D depression / pothole
                    radius = 3
                elif is_wear:
                    color = (0, 220, 255)    # Yellow: cracks / broken slabs
                    radius = 2
                else:
                    color = (70, 235, 90)    # Green: flat clear road plane
                    radius = 2
                cv2.circle(vis, (x, y), radius, color, -1, cv2.LINE_AA)

        # Compact legend badge in top-left
        cv2.rectangle(vis, (8, 8), (255, 34), (15, 15, 18), -1)
        cv2.putText(vis, "LiDAR 3D: Flat", (14, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (70, 235, 90), 1, cv2.LINE_AA)
        cv2.putText(vis, "Cracks", (118, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 220, 255), 1, cv2.LINE_AA)
        cv2.putText(vis, "Pothole", (178, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (45, 45, 255), 1, cv2.LINE_AA)
        return vis

    @staticmethod
    def render_residual_heatmap(
        bgr: np.ndarray,
        road_mask: np.ndarray,
        plane_residual: np.ndarray,
        scale: float,
    ) -> np.ndarray:
        """Render signed RANSAC road-plane residual (blue/red = depression, green = flat)."""
        roi = road_mask > 0
        # Invert sign so deeper depressions map to hot/red in TURBO/JET colormap
        dep_norm = np.clip((-plane_residual) / max(0.05, scale), 0.0, 1.0)
        u8 = (dep_norm * 255.0).astype(np.uint8)
        cm = cv2.applyColorMap(u8, cv2.COLORMAP_JET)
        vis = (bgr.astype(np.float32) * 0.35).astype(np.uint8)
        vis[roi] = cv2.addWeighted(bgr, 0.30, cm, 0.70, 0)[roi]
        return vis

    @staticmethod
    def sample_point_cloud_json(
        img_rgb: np.ndarray,
        xyz: np.ndarray,
        us: np.ndarray,
        vs: np.ndarray,
        plane_residual: np.ndarray,
        dep_thr: float,
        max_points: int = 800,
    ) -> List[Dict[str, Any]]:
        if len(xyz) == 0:
            return []
        step = max(1, len(xyz) // max(1, max_points))
        out: List[Dict[str, Any]] = []
        for idx in range(0, len(xyz), step):
            u, v = int(us[idx]), int(vs[idx])
            r, g, b = [int(c) for c in img_rgb[v, u]]
            res = float(plane_residual[v, u])
            sev_color = "#ef4444" if res < dep_thr else ("#eab308" if res < dep_thr * 0.45 else "#22c55e")
            out.append({
                "x": round(float(xyz[idx, 0]), 3),
                "y": round(float(xyz[idx, 1]), 3),
                "z": round(float(xyz[idx, 2]), 3),
                "r": r,
                "g": g,
                "b": b,
                "residual": round(res, 4),
                "severity_color": sev_color,
            })
            if len(out) >= max_points:
                break
        return out

    @staticmethod
    def export_ascii_ply(point_cloud_sample: List[Dict[str, Any]]) -> str:
        """Export sampled 3D points as a lightweight ASCII `.ply` string for 3D viewers."""
        header = [
            "ply",
            "format ascii 1.0",
            f"element vertex {len(point_cloud_sample)}",
            "property float x",
            "property float y",
            "property float z",
            "property uchar red",
            "property uchar green",
            "property uchar blue",
            "end_header",
        ]
        color_map = {"#ef4444": (239, 68, 68), "#eab308": (234, 179, 8), "#22c55e": (34, 197, 94)}
        rows = [
            f"{p['x']} {p['y']} {p['z']} "
            + " ".join(str(c) for c in color_map.get(p["severity_color"], (p["r"], p["g"], p["b"])))
            for p in point_cloud_sample
        ]
        return "\n".join(header + rows) + "\n"
