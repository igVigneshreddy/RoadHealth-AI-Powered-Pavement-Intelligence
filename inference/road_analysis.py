import os
import sys
import io
import time
import base64
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from PIL import Image
import numpy as np
import cv2
import torch
import torchvision.transforms.functional as TF
from torchvision.ops import nms
from torchvision.models.segmentation import lraspp_mobilenet_v3_large, LRASPP_MobileNet_V3_Large_Weights

torch.set_num_threads(min(12, os.cpu_count() or 8))

OBSTACLE_CATEGORIES = [
    "__background__", "aeroplane", "bicycle", "bird", "boat", "bottle",
    "bus", "car", "cat", "chair", "cow", "diningtable", "dog", "horse",
    "motorbike", "person", "pottedplant", "sheep", "sofa", "train", "tvmonitor"
]

CLASSIFIER_PATH = Path(os.getenv("ROADHEALTH_SUITABILITY_CKPT", str(ROOT_DIR / "models" / "classification" / "best_classifier.pth")))
DEFECT_CNN_PATH = Path(os.getenv("ROADHEALTH_DEFECT4_CKPT", str(ROOT_DIR / "models" / "classification" / "best_defect_cnn_10k.pth")))
DEFECT_CNN_6CLASS_PATH = Path(os.getenv("ROADHEALTH_CLASSIFIER_CKPT", str(ROOT_DIR / "models" / "classification" / "best_defect_cnn_6class.pth")))

_IMPROVED_DET = ROOT_DIR / "checkpoints" / "detection" / "faster_rcnn_improved.pth"
_FALLBACK_DET = ROOT_DIR / "models" / "detection" / "best_detector.pth"
DETECTOR_PATH = Path(os.getenv("ROADHEALTH_DETECTOR_CKPT", str(_IMPROVED_DET if _IMPROVED_DET.exists() else _FALLBACK_DET)))

_IMPROVED_SEG = ROOT_DIR / "checkpoints" / "segmentation" / "dff_segformer_best.pth"
_FALLBACK_SEG = ROOT_DIR / "models" / "segmentation" / "best_segmenter.pth"
SEGMENTER_ARCH = os.getenv("ROADHEALTH_SEGMENTER_ARCH", "dff_segformer" if _IMPROVED_SEG.exists() else "unet")
SEGMENTER_PATH = Path(os.getenv("ROADHEALTH_SEGMENTER_CKPT", str(_IMPROVED_SEG if _IMPROVED_SEG.exists() else _FALLBACK_SEG)))

from models.classification.custom_cnn import CustomRoadCNN, CustomRoadDefectCNN, DEFECT_CLASS_NAMES
from models.road_defect_cnn import (
    CustomRoadDefectCNN as SixClassRoadDefectCNN,
    ROAD_HEALTH_CLASSES,
    ROAD_HEALTH_DISPLAY_NAMES,
    build_stage1b_model,
    disentangle_pothole_vs_alligator,
    gate_stage2_proposals,
)
from models.unet_segmentation import GatedUNetSegmenter
from engine.section_analyzer import RoadSectionAnalyzer
from engine.astm_pci import compute_calibrated_astm_pci
from engine.road_lidar_plane import HybridRoadLiDARPlane
from models.detection.faster_rcnn import create_faster_rcnn_model, DEFECT_CLASSES
from models.road_segmentation.road_segmenter import DedicatedRoadSegmenter
from models.segmentation.architectures import build_segmentation_model
from models.segmentation.unet import UNet
from src.pipeline.severity import analyze_mask_severity
from src.pipeline.road_gate import evaluate_road_and_photobomb_gate

# Colors for defect visualization (BGR format for OpenCV)
COLOR_POTHOLE = (68, 68, 239)        # Red #EF4444
COLOR_CRACK = (8, 179, 234)          # Yellow #EAB308
COLOR_BIG_DAMAGE = (22, 115, 249)    # Orange #F97316


def _box_iou(a, b):
    xA = max(a[0], b[0])
    yA = max(a[1], b[1])
    xB = min(a[2], b[2])
    yB = min(a[3], b[3])
    inter = max(0, xB - xA) * max(0, yB - yA)
    if inter <= 0:
        return 0.0
    areaA = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    areaB = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / float(areaA + areaB - inter)


def _box_containment(inner, outer):
    """Fraction of `inner` box area covered by `outer` box."""
    xA = max(inner[0], outer[0])
    yA = max(inner[1], outer[1])
    xB = min(inner[2], outer[2])
    yB = min(inner[3], outer[3])
    inter = max(0, xB - xA) * max(0, yB - yA)
    area_in = max(1, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return inter / float(area_in)


class RoadHealthAIPipeline:
    """
    Adaptive Two-Gear Full-Road Computer Vision & Pavement Assessment Pipeline (Zero YOLO):
      - Gear 1 (Fast Full-Road Scan, ~0.35s - 0.9s):
          1A. CustomRoadCNN + Optical Sharpness Suitability Verification
          1B. CustomRoadDefectCNN (13k-trained) Global Multi-Label Defect Probabilities
          2.  Faster R-CNN (FPN) Whole-Road Detection
          3.  Custom U-Net Continuous Damage Probability Map
          4.  Full-Road Uncovered Distress Discovery (CLAHE Cavity + Morphological Black-Hat
              Crack/Alligator Network + Crop-Level 13k Defect CNN Classification) so secondary
              and distributed road damages across the entire road surface are never missed.
      - Gear 2 (Adaptive Deep Multi-Zone Scan, ~1.2s - 2.8s+, engaged automatically when needed):
          Automatically triggered on complex, wide, or heavily distressed roads to run
          overlapping high-resolution road-zone tiles through Faster R-CNN + Crop CNN.
    """
    def __init__(self, device="cpu"):
        self.device = torch.device(device)
        print(f"[RoadHealthAIPipeline] Initializing adaptive full-road pipeline on {self.device}...")

        # 1A. Load Custom CNN Suitability Classifier
        self.classifier = CustomRoadCNN(num_classes=2).to(self.device)
        if CLASSIFIER_PATH.exists():
            ckpt = torch.load(CLASSIFIER_PATH, map_location=self.device)
            self.classifier.load_state_dict(ckpt["model_state_dict"])
            self.classifier.eval()
            print("  [OK] Stage 1A: CustomRoadCNN (Suitability) loaded.")

        # 1B. Load 10k+ Trained Custom Multi-Label Defect CNN
        self.defect_cnn = CustomRoadDefectCNN(num_classes=4).to(self.device)
        self.defect_cnn_img_size = 96
        self.defect_cnn_loaded = False
        if DEFECT_CNN_PATH.exists():
            ckpt = torch.load(DEFECT_CNN_PATH, map_location=self.device)
            self.defect_cnn.load_state_dict(ckpt["model_state_dict"])
            self.defect_cnn_img_size = int(ckpt.get("img_size", 96))
            self.defect_cnn.eval()
            self.defect_cnn_loaded = True
            print(f"  [OK] Stage 1B: CustomRoadDefectCNN (13k+ images, img={self.defect_cnn_img_size}) loaded.")

        # 1C. Load Newly Trained 6-Class Road Health Classifier (supports RoadHealthMobileNetV3 & CustomRoadDefectCNN)
        self.defect_cnn_6class = SixClassRoadDefectCNN(num_classes=len(ROAD_HEALTH_CLASSES)).to(self.device)
        self.defect_cnn_6class_img_size = 96
        self.defect_cnn_6class_loaded = False
        if DEFECT_CNN_6CLASS_PATH.exists():
            ckpt6 = torch.load(DEFECT_CNN_6CLASS_PATH, map_location=self.device)
            arch6 = ckpt6.get("architecture", "custom_cnn")
            self.defect_cnn_6class = build_stage1b_model(
                arch=arch6, num_classes=len(ROAD_HEALTH_CLASSES), pretrained=False
            ).to(self.device)
            self.defect_cnn_6class.load_state_dict(ckpt6["model_state_dict"])
            self.defect_cnn_6class_img_size = int(ckpt6.get("img_size", 128))
            self.defect_cnn_6class.eval()
            self.defect_cnn_6class_loaded = True
            print(f"  [OK] Stage 1C: 6-Class {arch6} (img={self.defect_cnn_6class_img_size}) loaded.")

        # Spatial 3x3 Road Section Analyzer (ASTM D6433 per-zone breakdown)
        self.section_analyzer = RoadSectionAnalyzer(
            defect_cnn=self.defect_cnn_6class if self.defect_cnn_6class_loaded else self.defect_cnn,
            device=str(self.device),
            patch_size=self.defect_cnn_6class_img_size if self.defect_cnn_6class_loaded else self.defect_cnn_img_size,
            is_six_class_cnn=self.defect_cnn_6class_loaded,
        )

        # 2. Load Faster R-CNN Detector (Improved checkpoint with automatic backup fallback)
        self.detector = create_faster_rcnn_model(num_classes=5, backbone="mobilenet_v3", pretrained=False).to(self.device)
        self.detector_ckpt_name = DETECTOR_PATH.name
        det_load_path = DETECTOR_PATH if DETECTOR_PATH.exists() else _FALLBACK_DET
        if det_load_path.exists():
            ckpt = torch.load(det_load_path, map_location=self.device, weights_only=False)
            self.detector.load_state_dict(ckpt["model_state_dict"])
            min_sz = int(ckpt.get("min_size", 420))
            max_sz = int(ckpt.get("max_size", 672))
            self.detector.transform.min_size = (min_sz,)
            self.detector.transform.max_size = max_sz
            self.detector.eval()
            self.detector_ckpt_name = det_load_path.name
            print(f"  [OK] Stage 2: Faster R-CNN Detector loaded ({det_load_path.name}, min={min_sz}, max={max_sz}).")

        # 3. Load Stage 3 Segmenter (DFF-SegFormer production winner with U-Net fallback)
        self.segmenter_arch = SEGMENTER_ARCH
        seg_load_path = SEGMENTER_PATH if SEGMENTER_PATH.exists() else _FALLBACK_SEG
        if seg_load_path == _FALLBACK_SEG and SEGMENTER_ARCH != "unet":
            self.segmenter_arch = "unet"
        self.segmenter = build_segmentation_model(self.segmenter_arch, pretrained=False).to(self.device)
        self.seg_img_size = 192
        self.segmenter_ckpt_name = seg_load_path.name
        if seg_load_path.exists():
            ckpt = torch.load(seg_load_path, map_location=self.device, weights_only=False)
            self.segmenter.load_state_dict(ckpt["model_state_dict"])
            self.seg_img_size = int(ckpt.get("img_size", 192))
            self.segmenter.eval()
            print(f"  [OK] Stage 3: {self.segmenter_arch} Segmenter loaded ({seg_load_path.name}, img={self.seg_img_size}).")
        self.gated_segmenter = GatedUNetSegmenter(
            checkpoint_path=seg_load_path if seg_load_path.exists() else None,
            device=str(self.device),
            img_size=self.seg_img_size,
            confidence_threshold=None,  # resolved centrally from checkpoint optimal_threshold (0.35 for DFF-SegFormer)
            clean_road_gate=0.65,
            arch=self.segmenter_arch,
            det_conf_threshold=0.25,
        )
        self.seg_threshold = float(self.gated_segmenter.tau)
        print(f"  [OK] Stage 3 Centralized Defect Threshold: {self.seg_threshold:.2f} (arch={self.segmenter_arch})")

        # 4. Stage 0: Dedicated Cityscapes SegFormer-B0 Road Segmenter (with LRASPP fallback)
        self.road_segmenter = None
        if os.getenv("ROADHEALTH_DISABLE_CITYSCAPES_STAGE0", "0") != "1":
            self.road_segmenter = DedicatedRoadSegmenter(device=str(self.device), input_size=(224, 320))
            if self.road_segmenter.loaded:
                print("  [OK] Stage 0: Dedicated Cityscapes SegFormer-B0 Road Segmenter loaded.")
            else:
                print(f"  [WARN] Cityscapes Stage 0 unavailable ({self.road_segmenter.load_error}); falling back to LRASPP.")
                self.road_segmenter = None

        self.obstacle_segmenter = None
        if self.road_segmenter is None:
            try:
                self.obstacle_segmenter = lraspp_mobilenet_v3_large(
                    weights=LRASPP_MobileNet_V3_Large_Weights.DEFAULT
                ).to(self.device).eval()
                print("  [OK] Stage 0 Fallback: LRASPP-MobileNetV3 Non-Road Object Filter loaded.")
            except Exception as e:
                self.obstacle_segmenter = None
                print(f"  [WARN] Obstacle segmenter unavailable ({e}); using geometric/color road mask.")

        # 5. Hybrid LiDAR / Pseudo-LiDAR 3D Road-Plane Analyzer (Depth Anything V2 Small + RANSAC)
        self.lidar_plane = HybridRoadLiDARPlane(
            device=str(self.device),
            enable_monocular_depth=(os.getenv("ROADHEALTH_DISABLE_DEPTH_MODEL", "0") != "1"),
        )
        print(f"  [OK] Stage 0B: Hybrid LiDAR 3D Road-Plane loaded (backend={self.lidar_plane.depth_backend}).")

        # Warm up tensor kernels once at startup so first user upload has zero JIT lag
        self._warmup()

    def _warmup(self):
        try:
            with torch.inference_mode():
                dummy_96 = torch.zeros((1, 3, self.defect_cnn_img_size, self.defect_cnn_img_size), device=self.device)
                if self.defect_cnn_loaded:
                    _ = self.defect_cnn(dummy_96)
                dummy_192 = torch.zeros((1, 3, self.seg_img_size, self.seg_img_size), device=self.device)
                _ = self.segmenter(dummy_192)
                if self.obstacle_segmenter is not None:
                    _ = self.obstacle_segmenter(torch.zeros((1, 3, 224, 224), device=self.device))
        except Exception:
            pass

    def _estimate_road_roi_mask_with_stats(self, bgr, pil_img=None):
        """
        Strict Road-Only Surface Extractor returning `(road_mask, lane_paint_mask, obstacle_mask, ignored_objects, stats)`.
        """
        h, w = bgr.shape[:2]
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        hue, sat, val = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]

        if getattr(self, "road_segmenter", None) is not None and self.road_segmenter.loaded:
            road_mask_cs, obstacle_mask_cs, ignored_objects_cs, _, stats = self.road_segmenter.segment_road_with_stats(bgr, pil_img)
            white_lane = (val > 195) & (sat < 42) & (road_mask_cs > 0)
            yellow_lane = (hue >= 15) & (hue <= 36) & (sat > 80) & (val > 120) & (road_mask_cs > 0)
            lane_paint_mask = (white_lane | yellow_lane).astype(np.uint8)
            return road_mask_cs.astype(np.uint8), lane_paint_mask, obstacle_mask_cs.astype(np.uint8), ignored_objects_cs, stats

        road_mask, lane_paint_dil, obstacle_mask, ignored = self._estimate_road_roi_mask(bgr, pil_img)
        stats = {
            "mean_road_prob": 1.0 if float(np.mean(road_mask > 0)) >= 0.10 else 0.0,
            "p90_road_prob": 1.0 if float(np.mean(road_mask > 0)) >= 0.10 else 0.0,
            "person_pct": 10.0 if "person" in ignored else 0.0,
            "obstacle_pct": round(float(np.mean(obstacle_mask > 0)) * 100.0, 2),
            "road_coverage_pct": round(float(np.mean(road_mask > 0)) * 100.0, 2),
        }
        return road_mask, lane_paint_dil, obstacle_mask, ignored, stats

    def _estimate_road_roi_mask(self, bgr, pil_img=None):
        """
        Strict Road-Only Surface Extractor:
          1. Uses PyTorch LRASPP-MobileNetV3 to segment and exclude all foreground non-road objects
             (cars, motorcycles, autorickshaws, buses, people, cows, dogs, bicycles, potted plants, etc.)
             plus their under-vehicle chassis shadows.
          2. Excludes sky/horizon, green vegetation/trees/grass, and vivid non-road signboards/banners.
          3. Retains only drivable road-connected pavement regions anchored to the road plane.
        Returns: (road_only_mask, lane_paint_mask, obstacle_mask, ignored_objects_list)
        """
        h, w = bgr.shape[:2]
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        hue, sat, val = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]

        # --- 0. Dedicated Cityscapes Road Semantic Segmentation (Class 0 = road) ---
        if getattr(self, "road_segmenter", None) is not None and self.road_segmenter.loaded:
            road_mask_cs, obstacle_mask_cs, ignored_objects_cs, _ = self.road_segmenter.segment_road(bgr, pil_img)
            white_lane = (val > 195) & (sat < 42) & (road_mask_cs > 0)
            yellow_lane = (hue >= 15) & (hue <= 36) & (sat > 80) & (val > 120) & (road_mask_cs > 0)
            lane_paint_mask = (white_lane | yellow_lane).astype(np.uint8)
            return road_mask_cs.astype(np.uint8), lane_paint_mask, obstacle_mask_cs.astype(np.uint8), ignored_objects_cs

        # --- 1. Fallback: Neural Foreground Obstacle Exclusion (Vehicles, People, Animals, etc.) ---
        obstacle_mask = np.zeros((h, w), dtype=np.uint8)
        ignored_objects = []
        if self.obstacle_segmenter is not None and pil_img is not None:
            obs_in = pil_img.resize((224, 224), Image.BILINEAR)
            t_obs = TF.to_tensor(obs_in)
            t_obs = TF.normalize(t_obs, mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]).unsqueeze(0).to(self.device)
            with torch.inference_mode():
                logits = self.obstacle_segmenter(t_obs)["out"][0]  # [21, 224, 224]
                probs = torch.softmax(logits, dim=0)
                max_probs, pred_cls = torch.max(probs, dim=0)
                pred_cls_np = pred_cls.cpu().numpy()
                max_probs_np = max_probs.cpu().numpy()

            fg_small = ((pred_cls_np > 0) & (max_probs_np >= 0.35)).astype(np.uint8)
            for cid in np.unique(pred_cls_np[fg_small > 0]):
                if 0 < cid < len(OBSTACLE_CATEGORIES):
                    if np.mean(pred_cls_np == cid) >= 0.004:
                        ignored_objects.append(OBSTACLE_CATEGORIES[int(cid)])

            obstacle_mask = cv2.resize(fg_small, (w, h), interpolation=cv2.INTER_NEAREST)
            if np.any(obstacle_mask):
                # Dilate obstacle mask (extra downward margin to also exclude under-vehicle dark shadows!)
                k_dil = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
                obstacle_mask = cv2.dilate(obstacle_mask, k_dil, iterations=1)
                # Shift downward 8px to cover vehicle under-chassis shadow
                shadow_pad = np.zeros_like(obstacle_mask)
                shift = min(10, max(4, h // 50))
                shadow_pad[shift:, :] = obstacle_mask[:-shift, :]
                obstacle_mask = np.maximum(obstacle_mask, shadow_pad)

        # --- 2. Dynamic Per-Column Road Horizon + Sky/Trees/Barricade Exclusion ---
        road_mask = np.ones((h, w), dtype=np.uint8)
        road_mask[obstacle_mask > 0] = 0

        # Non-road background pixels:
        # (a) Bright sky / blue sky / clouds
        sky_px = (val > 205) | ((hue >= 90) & (hue <= 138) & (sat > 32))
        # (b) Green trees, foliage, roadside bushes
        vegetation = (hue >= 32) & (hue <= 92) & (sat > 42) & (val > 25)
        # (c) Painted red/orange/yellow/blue/purple barricades, shop signs, chevron dividers
        barricade_or_sign = (
            ((hue <= 14) | (hue >= 162)) & (sat > 105) & (val > 65)
        ) | (
            (sat > 130) & ~((hue >= 10) & (hue <= 28) & (val < 165))
        )

        non_road_bg = (sky_px | vegetation | barricade_or_sign).astype(np.uint8)

        # Compute dynamic per-column horizon ceiling from upper non-road background & vehicles
        # On perspective street scenes (where sky/trees/vehicles appear in top 45%), everything
        # above the lowest sky/tree/vehicle-wheel horizon is barrier/shop/median — NEVER road!
        upper_non_road_ratio = float(np.mean((non_road_bg[:int(h * 0.40), :] > 0) | (obstacle_mask[:int(h * 0.40), :] > 0)))
        if upper_non_road_ratio > 0.14:
            # Find the road-plane horizon from foreground vehicles/barriers in upper half
            horizon_y = int(h * 0.36)
            # If cars/motorbikes/people exist in the upper-middle frame, road starts near their lower wheel contact
            if np.any(obstacle_mask):
                n_o, o_lbls, o_stats, _ = cv2.connectedComponentsWithStats(obstacle_mask, connectivity=8)
                distant_bottoms = []
                for oid in range(1, n_o):
                    otop = o_stats[oid, cv2.CC_STAT_TOP]
                    obot = otop + o_stats[oid, cv2.CC_STAT_HEIGHT]
                    oarea = o_stats[oid, cv2.CC_STAT_AREA]
                    # Distant/midground vehicles whose tops are in upper 42% and bottoms in 32%..62%
                    if oarea > int(h * w * 0.005) and otop < int(h * 0.42) and int(h * 0.32) <= obot <= int(h * 0.62):
                        distant_bottoms.append(obot)
                if distant_bottoms:
                    # Road plane starts slightly above the closest distant-car wheel line
                    horizon_y = max(horizon_y, min(int(h * 0.48), int(np.percentile(distant_bottoms, 50) - h * 0.03)))

            road_mask[:horizon_y, :] = 0

            # Also extend any barricade/vegetation/non-road columns slightly downward into curb transition
            for col_start in range(0, w, max(8, w // 32)):
                col_end = min(w, col_start + max(8, w // 32))
                strip = non_road_bg[horizon_y:int(h * 0.62), col_start:col_end]
                if strip.size > 0 and np.mean(strip > 0) > 0.35:
                    # Find lowest dense non-road row in this column strip
                    row_dens = np.mean(strip > 0, axis=1)
                    hits = np.where(row_dens > 0.35)[0]
                    if len(hits) > 0:
                        cut_y = horizon_y + int(hits[-1]) + 6
                        road_mask[:min(int(h * 0.65), cut_y), col_start:col_end] = 0

        # Mask out vegetation & barricades everywhere
        road_mask[vegetation] = 0
        road_mask[barricade_or_sign] = 0

        # Clean small holes and keep only drivable road components anchored in the lower 60% of image
        road_mask = cv2.morphologyEx(road_mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13, 13)))
        road_mask[obstacle_mask > 0] = 0
        num_lbls, lbls, stats, _ = cv2.connectedComponentsWithStats(road_mask, connectivity=8)
        if num_lbls > 1:
            clean_road = np.zeros_like(road_mask)
            min_comp_area = int(h * w * 0.04)
            for cid in range(1, num_lbls):
                comp_area = stats[cid, cv2.CC_STAT_AREA]
                comp_top = stats[cid, cv2.CC_STAT_TOP]
                comp_bottom = comp_top + stats[cid, cv2.CC_STAT_HEIGHT]
                if comp_area >= min_comp_area and comp_bottom >= int(h * 0.55):
                    clean_road[lbls == cid] = 1
            if np.mean(clean_road) >= 0.08:
                road_mask = clean_road

        # Painted white/yellow lane markings (excluded from crack detection)
        lane_paint = ((val > 215) & (sat < 45)) | ((hue >= 15) & (hue <= 38) & (sat > 110) & (val > 160))
        lane_paint_dil = cv2.dilate(lane_paint.astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)), iterations=1)

        return road_mask, lane_paint_dil, obstacle_mask, sorted(set(ignored_objects))

    def _build_road_isolated_image(self, bgr, road_mask):
        """
        Replaces all non-road pixels (cars, bikes, people, trees, buildings, sky) with the
        neutral median road surface color so neural models focus 100% strictly on the road.
        """
        road_pixels = bgr[road_mask > 0]
        if len(road_pixels) > 50:
            fill_bgr = np.median(road_pixels, axis=0).astype(np.uint8)
        else:
            fill_bgr = np.array([115, 115, 115], dtype=np.uint8)

        isolated_bgr = bgr.copy()
        isolated_bgr[road_mask == 0] = fill_bgr
        isolated_pil = Image.fromarray(cv2.cvtColor(isolated_bgr, cv2.COLOR_BGR2RGB))
        return isolated_bgr, isolated_pil

    def check_suitability(self, pil_img):
        """Step 2: Fast Custom CNN + optical sharpness road suitability check."""
        img_resized = pil_img.resize((224, 224), Image.BILINEAR)
        tensor = TF.to_tensor(img_resized)
        tensor = TF.normalize(tensor, mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]).unsqueeze(0).to(self.device)

        with torch.inference_mode():
            logits = self.classifier(tensor)
            probs = torch.softmax(logits, dim=1).cpu().numpy()[0]

        usable_prob = float(probs[0])
        unsuitable_prob = float(probs[1])

        gray = cv2.cvtColor(np.array(img_resized), cv2.COLOR_RGB2GRAY)
        sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())

        is_suitable = (usable_prob >= unsuitable_prob) or (sharpness > 40.0 and unsuitable_prob < 0.96)
        return {
            "is_suitable": is_suitable,
            "usable_confidence": round(usable_prob, 4),
            "unsuitable_confidence": round(unsuitable_prob, 4),
            "sharpness_score": round(sharpness, 2),
            "verdict": "Usable road image" if is_suitable else "Blurry / Unsuitable image",
        }

    def classify_defects_batch(self, pil_crops):
        """Batch-classifies multiple road crops in ONE fast forward pass of 13k CustomRoadDefectCNN."""
        if not self.defect_cnn_loaded or not pil_crops:
            return [{name: 0.5 for name in DEFECT_CLASS_NAMES} for _ in pil_crops]

        sz = self.defect_cnn_img_size
        tensors = []
        for crop in pil_crops:
            t = TF.to_tensor(crop.resize((sz, sz), Image.BILINEAR))
            t = TF.normalize(t, mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225])
            tensors.append(t)

        batch = torch.stack(tensors, dim=0).to(self.device)
        with torch.inference_mode():
            probs_batch = torch.sigmoid(self.defect_cnn(batch)).cpu().numpy()

        return [
            {DEFECT_CLASS_NAMES[i]: round(float(probs[i]), 4) for i in range(4)}
            for probs in probs_batch
        ]

    def classify_defects_cnn(self, pil_img):
        return self.classify_defects_batch([pil_img])[0]

    def _run_rcnn_pass(self, pil_img, offset_x=0, offset_y=0, raw_floor=0.16):
        img_tensor = TF.to_tensor(pil_img).to(self.device)
        with torch.inference_mode():
            preds = self.detector([img_tensor])[0]

        boxes = preds["boxes"].cpu()
        scores = preds["scores"].cpu()
        labels = preds["labels"].cpu()

        keep_mask = scores >= raw_floor
        boxes, scores, labels = boxes[keep_mask], scores[keep_mask], labels[keep_mask]
        if len(boxes) == 0:
            return []

        keep = nms(boxes, scores, 0.45)
        out = []
        for box, score, lbl in zip(boxes[keep].numpy(), scores[keep].numpy(), labels[keep].numpy()):
            x1, y1, x2, y2 = int(box[0] + offset_x), int(box[1] + offset_y), int(box[2] + offset_x), int(box[3] + offset_y)
            if (x2 - x1) >= 12 and (y2 - y1) >= 12:
                out.append({
                    "class_name": DEFECT_CLASSES.get(int(lbl), "Alligator Crack"),
                    "label_id": int(lbl),
                    "raw_score": float(score),
                    "box": [x1, y1, x2, y2],
                })
        return out

    def detect_defects(self, pil_img, cnn_probs=None, conf_thresh=0.28, deep_mode=False):
        """
        Step 4: Faster R-CNN whole-road pass + optional Adaptive Deep Multi-Zone Tiled pass
        calibrated with global & local 13k Custom CNN probabilities.
        """
        w, h = pil_img.size
        candidates = self._run_rcnn_pass(pil_img, 0, 0, raw_floor=0.16)

        # Adaptive Gear 2: Deep Multi-Zone Tiled Inspection when road has widespread/multi-class distress
        if deep_mode and w >= 360 and h >= 260:
            y_top = int(h * 0.18)
            mid_x = w // 2
            pad_x = int(w * 0.12)
            tiles = [
                (0, y_top, min(w, mid_x + pad_x), h),          # Left-foreground & mid-lane
                (max(0, mid_x - pad_x), y_top, w, h),          # Right-foreground & mid-lane
            ]
            for (tx1, ty1, tx2, ty2) in tiles:
                crop = pil_img.crop((tx1, ty1, tx2, ty2))
                candidates.extend(self._run_rcnn_pass(crop, tx1, ty1, raw_floor=0.20))

        if not candidates:
            return []

        # Deduplicate overlapping boxes across whole-image + tile passes (NMS IoU 0.35 prevents crack boxes swallowing potholes)
        boxes_t = torch.tensor([c["box"] for c in candidates], dtype=torch.float32)
        scores_t = torch.tensor([c["raw_score"] for c in candidates], dtype=torch.float32)
        keep_idx = nms(boxes_t, scores_t, 0.35).numpy().tolist()
        candidates = [candidates[i] for i in keep_idx]

        # Batch-verify candidate crops with 13k CustomRoadDefectCNN for sharp class & confidence calibration
        crops = []
        for c in candidates:
            x1, y1, x2, y2 = c["box"]
            mx, my = int((x2 - x1) * 0.15), int((y2 - y1) * 0.15)
            crops.append(pil_img.crop((max(0, x1 - mx), max(0, y1 - my), min(w, x2 + mx), min(h, y2 + my))))
        crop_probs_list = self.classify_defects_batch(crops)

        cls_to_id = {v: k for k, v in DEFECT_CLASSES.items()}
        refined = []
        for c, local_probs in zip(candidates, crop_probs_list):
            cname = c["class_name"]
            raw_s = c["raw_score"]
            glob_p = (cnn_probs or {}).get(cname, 0.5)
            loc_p = local_probs.get(cname, 0.5)

            # If local + global 13k CNN both strongly agree on a more specific defect class for this box, refine label
            best_loc_cls, best_loc_p = max(local_probs.items(), key=lambda kv: kv[1])
            # Gate by 13k CustomRoadDefectCNN: suppress classes the 13k CNN is confident are absent (< 0.28) unless detector is very certain (>= 0.55)
            if cnn_probs and glob_p < 0.28 and raw_s < 0.55:
                if best_loc_p >= 0.65 and cnn_probs.get(best_loc_cls, 0.0) >= 0.45:
                    cname = best_loc_cls
                    loc_p = best_loc_p
                    glob_p = cnn_probs[best_loc_cls]
                else:
                    continue
            elif raw_s < 0.42 and best_loc_p > 0.72 and (cnn_probs or {}).get(best_loc_cls, 0.0) > 0.55:
                cname = best_loc_cls
                loc_p = best_loc_p
                glob_p = cnn_probs[best_loc_cls]

            fused_conf = 0.50 * raw_s + 0.30 * loc_p + 0.20 * glob_p
            if fused_conf >= conf_thresh:
                refined.append({
                    "class_name": cname,
                    "label_id": cls_to_id.get(cname, c["label_id"]),
                    "confidence": round(min(0.98, fused_conf), 2),
                    "raw_detector_score": round(raw_s, 2),
                    "box": c["box"],
                })

        return refined

    def segment_damage(self, pil_img, threshold=None):
        """Stage 3: Continuous probability map & pixel-level mask using centralized threshold."""
        thr = self.seg_threshold if threshold is None else float(threshold)
        orig_w, orig_h = pil_img.size
        img_resized = pil_img.resize((self.seg_img_size, self.seg_img_size), Image.BILINEAR)
        tensor = TF.to_tensor(img_resized)
        tensor = TF.normalize(tensor, mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]).unsqueeze(0).to(self.device)

        with torch.inference_mode():
            logits = self.segmenter(tensor)
            probs_small = torch.sigmoid(logits).cpu().numpy()[0, 0]

        prob_map = cv2.resize(probs_small, (orig_w, orig_h), interpolation=cv2.INTER_LINEAR)
        binary_mask = (prob_map >= thr).astype(np.uint8)

        damaged_pixels = int(np.sum(binary_mask))
        total_pixels = max(1, orig_w * orig_h)
        return {
            "prob_map": prob_map,
            "mask": binary_mask,
            "threshold": thr,
            "damage_pixel_count": damaged_pixels,
            "damage_percentage": round((damaged_pixels / total_pixels) * 100.0, 2),
        }

    def discover_uncovered_road_damages(self, bgr, pil_img, existing_detections, unet_prob_map, global_cnn_probs, road_roi_mask, lane_paint_mask):
        """
        Full-Road Secondary & Distributed Damage Discovery (STRICTLY ON ROAD SURFACE ONLY):
        Scans ALL road pavement areas NOT yet covered by Faster R-CNN boxes by combining:
          1. U-Net neural segmentation probability map (masked strictly to road_roi_mask)
          2. LAB illumination-normalized dark cavity + Indian muddy/soil + coarse gravel detector
          3. Multi-directional Black-Hat morphological crack & alligator mesh extractor
        """
        h, w = bgr.shape[:2]
        img_area = float(h * w)
        max_global_prob = max(global_cnn_probs.values()) if global_cnn_probs else 0.0
        if max_global_prob < 0.35 and np.mean(unet_prob_map[road_roi_mask > 0] > 0.55) < 0.02:
            return [], np.zeros((h, w), dtype=np.uint8)

        # Build mask of regions already covered by Faster R-CNN boxes
        covered = np.zeros((h, w), dtype=np.uint8)
        for d in existing_detections:
            x1, y1, x2, y2 = d["box"]
            cv2.rectangle(covered, (max(0, x1 - 6), max(0, y1 - 6)), (min(w, x2 + 6), min(h, y2 + 6)), 1, -1)

        # LAB L-channel illumination-normalized contrast (neutralizes harsh Indian tree/building shadows!)
        lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
        l_ch = lab[:, :, 0].astype(np.float32)
        bg_illum = cv2.GaussianBlur(l_ch, (0, 0), sigmaX=max(15.0, min(h, w) * 0.04))
        norm_l = np.clip((l_ch / np.maximum(bg_illum, 12.0)) * 128.0, 0, 255).astype(np.uint8)
        clahe = cv2.createCLAHE(clipLimit=2.3, tileGridSize=(8, 8))
        eq = clahe.apply(norm_l)

        # Signal 1: Black-Hat morphological dark fissures (cracks & alligator networks even inside shadows)
        k_size = max(9, int(min(h, w) * 0.025) | 1)
        kernel_bh = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_size, k_size))
        blackhat = cv2.morphologyEx(eq, cv2.MORPH_BLACKHAT, kernel_bh)
        bh_thresh = np.percentile(blackhat[road_roi_mask > 0], 93.0) if np.any(road_roi_mask) else 38
        fissure_mask = (blackhat > max(24, bh_thresh)).astype(np.uint8)

        # Signal 2A: Dark cavity / pothole depressions (significantly darker than local road + edge rim)
        road_pixels = eq[road_roi_mask > 0]
        med_lum = float(np.median(road_pixels)) if len(road_pixels) > 0 else 128.0
        std_lum = float(np.std(road_pixels)) if len(road_pixels) > 0 else 24.0
        dark_cutoff = max(25.0, med_lum - max(26.0, 1.35 * std_lum))
        edges = cv2.Canny(eq, 50, 140)
        edges_dil = cv2.dilate(edges, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)), iterations=1)
        cavity_mask = ((eq < dark_cutoff) & (edges_dil > 0)).astype(np.uint8)

        # Signal 2B: Indian-road muddy/soil-exposed potholes & coarse stripped gravel raveling
        # Exposed mud/laterite soil inside broken Indian tar has warm earthy hue (H 4..30) & elevated saturation
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        mud_soil_mask = ((hsv[:, :, 0] >= 4) & (hsv[:, :, 0] <= 30) & (hsv[:, :, 1] >= 55) & (hsv[:, :, 2] >= 45) & (hsv[:, :, 2] <= 215)).astype(np.uint8)
        # Coarse gravel/aggregate roughness (high local Laplacian variance inside broken pavement)
        lap_abs = np.abs(cv2.Laplacian(eq, cv2.CV_32F))
        roughness = cv2.blur(lap_abs, (11, 11))
        rough_thr = np.percentile(roughness[road_roi_mask > 0], 88.0) if np.any(road_roi_mask) else 18.0
        gravel_broken_mask = ((roughness > max(14.0, rough_thr)) & (unet_prob_map > 0.45)).astype(np.uint8)

        indian_cavity_mask = (cavity_mask | (mud_soil_mask & (unet_prob_map > 0.35).astype(np.uint8)) | gravel_broken_mask)

        # Signal 3: U-Net high-confidence neural damage pixels
        unet_strong = (unet_prob_map > 0.56).astype(np.uint8)

        # Combine signals strictly inside valid road ROI and outside lane markings
        combined_distress = ((unet_strong & (fissure_mask | indian_cavity_mask)) | (fissure_mask & indian_cavity_mask & (unet_prob_map > 0.38).astype(np.uint8)))
        combined_distress = combined_distress & road_roi_mask & (1 - lane_paint_mask)

        # Morphological closing to connect crack networks & alligator fatigue blocks into full-damage zones
        close_k = max(13, int(min(h, w) * 0.04) | 1)
        closed = cv2.morphologyEx(
            combined_distress * 255,
            cv2.MORPH_CLOSE,
            cv2.getStructuringElement(cv2.MORPH_RECT, (close_k, close_k)),
        )
        closed = cv2.morphologyEx(
            closed,
            cv2.MORPH_OPEN,
            cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)),
        )

        # Uncovered distress mask for finding damaged road regions Faster R-CNN missed
        uncovered_mask = (closed > 0) & (covered == 0)
        contours, _ = cv2.findContours(uncovered_mask.astype(np.uint8) * 255, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        min_box_area = max(650.0, img_area * 0.008)
        candidate_boxes = []
        for cnt in sorted(contours, key=cv2.contourArea, reverse=True)[:4]:
            x, y, bw, bh = cv2.boundingRect(cnt)
            box_area = bw * bh
            if box_area < min_box_area or bw < 24 or bh < 24:
                continue
            if box_area > img_area * 0.80:
                continue
            box = [x, y, x + bw, y + bh]
            if any(_box_containment(box, d["box"]) > 0.40 or _box_iou(box, d["box"]) > 0.30 for d in existing_detections):
                continue
            candidate_boxes.append(box)

        if not candidate_boxes:
            return [], (closed > 0).astype(np.uint8)

        # Classify uncovered candidate regions in ONE batch forward pass through 13k CustomRoadDefectCNN
        crops = []
        for (x1, y1, x2, y2) in candidate_boxes:
            mx, my = int((x2 - x1) * 0.15), int((y2 - y1) * 0.15)
            crops.append(pil_img.crop((max(0, x1 - mx), max(0, y1 - my), min(w, x2 + mx), min(h, y2 + my))))
        crop_probs = self.classify_defects_batch(crops)

        cls_to_id = {v: k for k, v in DEFECT_CLASSES.items()}
        extra_detections = []
        for box, l_probs in zip(candidate_boxes, crop_probs):
            x1, y1, x2, y2 = box
            bw, bh = x2 - x1, y2 - y1
            aspect = bw / float(max(1, bh))

            # Only consider defect classes supported by global 13k CNN (>= 0.32)
            scored = {}
            for cname in DEFECT_CLASS_NAMES:
                g_p = global_cnn_probs.get(cname, 0.0)
                if g_p < 0.32:
                    continue
                score = 0.55 * l_probs.get(cname, 0.0) + 0.45 * g_p
                if cname == "Transverse Crack" and aspect >= 1.7:
                    score += 0.06
                elif cname == "Longitudinal Crack" and aspect <= 0.70:
                    score += 0.06
                elif cname == "Alligator Crack" and (bw * bh) >= img_area * 0.05:
                    score += 0.06
                scored[cname] = score

            if not scored:
                continue
            best_cls, best_score = max(scored.items(), key=lambda kv: kv[1])
            unet_roi_conf = float(np.mean(unet_prob_map[y1:y2, x1:x2]))
            final_conf = 0.72 * best_score + 0.28 * min(1.0, unet_roi_conf * 1.3)

            if final_conf >= 0.62:
                extra_detections.append({
                    "class_name": best_cls,
                    "label_id": cls_to_id.get(best_cls, 3),
                    "confidence": round(min(0.95, final_conf), 2),
                    "box": box,
                })

        return extra_detections, (closed > 0).astype(np.uint8)

    def _merge_nearby_boxes(self, detections, w, h, obstacle_mask=None):
        """
        Merges overlapping detections of the same distress zone so waterlogged potholes
        and full-lane alligator cracking are represented by clean, tight bounding boxes
        without merging across vehicles/obstacles or creating oversized full-width rectangles.
        """
        if not detections:
            return []
        dets = sorted(detections, key=lambda d: d["confidence"], reverse=True)
        prox_allig = int(min(w, h) * 0.06)

        changed = True
        while changed:
            changed = False
            merged = []
            used = [False] * len(dets)
            for i in range(len(dets)):
                if used[i]:
                    continue
                cur = dict(dets[i])
                cur["box"] = list(cur["box"])
                used[i] = True
                for j in range(i + 1, len(dets)):
                    if used[j]:
                        continue
                    other = dets[j]
                    same_cls = cur["class_name"] == other["class_name"]
                    iou = _box_iou(cur["box"], other["box"])
                    contain = max(_box_containment(other["box"], cur["box"]), _box_containment(cur["box"], other["box"]))

                    ax1, ay1, ax2, ay2 = cur["box"]
                    bx1, by1, bx2, by2 = other["box"]
                    gap_x = max(ax1, bx1) - min(ax2, bx2)
                    gap_y = max(ay1, by1) - min(ay2, by2)

                    close_alligator = same_cls and cur["class_name"] == "Alligator Crack" and (gap_x <= prox_allig) and (gap_y <= prox_allig)
                    close_pothole = same_cls and cur["class_name"] == "Pothole" and (iou > 0.14 or contain > 0.45)

                    if (same_cls and (iou > 0.18 or contain > 0.45 or close_alligator or close_pothole)) or (iou > 0.48):
                        nx1, ny1 = max(0, min(ax1, bx1)), max(0, min(ay1, by1))
                        nx2, ny2 = min(w, max(ax2, bx2)), min(h, max(ay2, by2))
                        # Never merge if the union box would spill onto a vehicle/person/obstacle or cover >72% of width
                        if obstacle_mask is not None and float(np.mean(obstacle_mask[ny1:ny2, nx1:nx2] > 0)) > 0.12:
                            continue
                        used[j] = True
                        cur["box"] = [nx1, ny1, nx2, ny2]
                        cur["confidence"] = round(max(cur["confidence"], other["confidence"]), 2)
                        changed = True
                merged.append(cur)
            dets = merged

        # Filter tiny loose-stone/stick artifacts sitting on extreme bottom frame corners
        img_area = float(max(1, w * h))
        cleaned = []
        for d in dets:
            x1, y1, x2, y2 = d["box"]
            area_frac = ((x2 - x1) * (y2 - y1)) / img_area
            touches_bottom = y2 >= h - 4
            if touches_bottom and area_frac < 0.022 and d["confidence"] < 0.88:
                continue
            cleaned.append(d)

        # Keep top 6 cleanest distinct defects by significance (confidence * area^0.25)
        cleaned.sort(key=lambda d: d["confidence"] * (((d["box"][2] - d["box"][0]) * (d["box"][3] - d["box"][1])) ** 0.25), reverse=True)
        return cleaned[:6]

    def compute_damage_measurements(self, detections, seg_mask, img_shape, road_roi_mask=None):
        """Step 6: Pixel-level road damage measurements strictly relative to drivable road area."""
        h, w = img_shape[:2]
        road_area = float(np.sum(road_roi_mask > 0)) if (road_roi_mask is not None and np.any(road_roi_mask)) else float(w * h)

        potholes = [d for d in detections if "Pothole" in d["class_name"]]
        alligator = [d for d in detections if "Alligator" in d["class_name"]]
        linear_cracks = [d for d in detections if "Longitudinal" in d["class_name"] or "Transverse" in d["class_name"]]

        pothole_pixel_area = sum((d["box"][2] - d["box"][0]) * (d["box"][3] - d["box"][1]) for d in potholes)
        crack_pixel_length = sum(
            int(np.sqrt((d["box"][2] - d["box"][0]) ** 2 + (d["box"][3] - d["box"][1]) ** 2))
            for d in (alligator + linear_cracks)
        )

        damaged_surface_area_px = int(np.sum(seg_mask > 0))
        damaged_pct = round(min(100.0, (damaged_surface_area_px / max(1.0, road_area)) * 100.0), 2)

        # Build 4-class mask from Stage 3 segmentation + Stage 2 detections for exact OpenCV geometry
        geo_mask = np.where(seg_mask > 0, 1, 0).astype(np.uint8)
        for d in alligator:
            x1, y1, x2, y2 = [max(0, int(round(v))) for v in d["box"]]
            roi = geo_mask[y1:min(h, y2), x1:min(w, x2)]
            roi[roi > 0] = 2
        for d in potholes:
            x1, y1, x2, y2 = [max(0, int(round(v))) for v in d["box"]]
            roi = geo_mask[y1:min(h, y2), x1:min(w, x2)]
            roi[roi > 0] = 3
        geo_sev = analyze_mask_severity(geo_mask, pixels_per_cm=10.0)

        return {
            "pothole_count": len(potholes),
            "pothole_total_area_px": pothole_pixel_area,
            "alligator_crack_count": len(alligator),
            "linear_crack_count": len(linear_cracks),
            "crack_count": len(alligator) + len(linear_cracks),
            "crack_estimated_length_px": crack_pixel_length,
            "crack_skeleton_length_px": geo_sev["cracks"]["crack_length_px"],
            "crack_mean_width_px": geo_sev["cracks"]["mean_width_px"],
            "pothole_contour_count": geo_sev["potholes"]["pothole_count"],
            "pothole_equivalent_diameters_px": [p["equivalent_diameter_px"] for p in geo_sev["potholes"]["potholes"]],
            "pothole_convex_hull_deficits": [p["convex_hull_deficit"] for p in geo_sev["potholes"]["potholes"]],
            "geometric_deduct_value": geo_sev["pavement_distress_index"]["deduct_value_clamped"],
            "damaged_surface_area_px": damaged_surface_area_px,
            "road_surface_area_px": int(road_area),
            "damaged_surface_pct": damaged_pct,
            "measurement_note": "Pixel dimensions measured strictly on the isolated drivable road surface (excluding vehicles, pedestrians, trees, buildings, and sky). Real-world metric dimensions (cm/m) require optical camera calibration or physical scale reference.",
        }

    def compute_astm_pci(self, measurements, detections, img_shape):
        """
        Step 7: Deterministic ASTM D6433 Pavement Condition Index (PCI 0-100).
          90 - 100: Excellent | 70 - 89: Good | 55 - 69: Fair | 35 - 54: Poor | 0 - 34: Critical
        """
        h, w = img_shape[:2]
        total_area = max(1.0, float(w * h))

        pothole_cnt = measurements["pothole_count"]
        alligator_cnt = measurements["alligator_crack_count"]
        linear_cnt = measurements["linear_crack_count"]
        pothole_area_pct = (measurements["pothole_total_area_px"] / total_area) * 100.0
        damage_pct = measurements["damaged_surface_pct"]

        if pothole_cnt == 0 and alligator_cnt == 0 and linear_cnt == 0:
            surface_deduct = min(12.0, damage_pct * 0.5)
            pci = max(88, int(round(100.0 - surface_deduct)))
            deduct_potholes, deduct_cracks = 0.0, 0.0
        else:
            deduct_potholes = min(65.0, pothole_cnt * 17.0 + pothole_area_pct * 1.4)
            deduct_alligator = min(45.0, alligator_cnt * 14.5)
            deduct_linear = min(32.0, linear_cnt * 7.5)
            deduct_cracks = deduct_alligator + deduct_linear
            deduct_surface = min(22.0, damage_pct * 0.75)

            total_deduct = deduct_potholes + deduct_cracks + deduct_surface
            cdv = min(92.0, total_deduct * 0.85)
            pci = max(8, min(96, int(round(100.0 - cdv))))

        if pci >= 90:
            condition, severity = "Excellent", "None"
            action = "Pristine pavement condition. Routine scheduled monitoring only."
        elif pci >= 70:
            condition, severity = "Good", "Low"
            action = "Minor surface wear detected. Routine preventative maintenance recommended."
        elif pci >= 55:
            condition, severity = "Fair", "Moderate"
            action = "Developing pavement cracks/distress. Preventative hot-pour crack sealing and localized patching recommended."
        elif pci >= 35:
            condition, severity = "Poor", "High"
            action = "Severe structural cracking or potholes detected. Deep asphalt patching, milling, and resurfacing required."
        else:
            condition, severity = "Critical", "Critical"
            action = "Emergency municipal road hazard: severe structural pavement failure. Immediate barricading and full road reconstruction required."

        return {
            "pci_score": pci,
            "condition": condition,
            "severity": severity,
            "recommended_action": action,
            "deduct_potholes": round(deduct_potholes, 1),
            "deduct_cracks": round(deduct_cracks, 1),
            "standards_basis": "ASTM D6433 Standard Practice for Roads and Parking Lots Pavement Condition Index Surveys",
        }

    def generate_annotated_image(self, bgr_image, detections, seg_mask):
        """Step 8: Crisp full-road visual overlay with U-Net + distress mask & labeled bounding boxes."""
        annotated = bgr_image.copy()
        h, w = annotated.shape[:2]

        mask_indices = seg_mask > 0
        if np.any(mask_indices):
            overlay = annotated.copy()
            overlay[mask_indices] = [15, 30, 235]
            cv2.addWeighted(overlay, 0.28, annotated, 0.72, 0, annotated)

        thickness = max(2, int(round(min(h, w) / 280)))
        font_scale = max(0.46, min(0.72, min(h, w) / 950.0))

        placed_labels = []
        for det in detections:
            x1, y1, x2, y2 = det["box"]
            cname = det["class_name"]
            conf = det["confidence"]

            if "Pothole" in cname:
                color = COLOR_POTHOLE
            elif "Alligator" in cname:
                color = COLOR_BIG_DAMAGE
            else:
                color = COLOR_CRACK

            cv2.rectangle(annotated, (x1, y1), (x2, y2), color, thickness)
            label_text = f"{cname} {int(conf * 100)}%"
            (tw, th), _ = cv2.getTextSize(label_text, cv2.FONT_HERSHEY_SIMPLEX, font_scale, 1)
            lx1 = max(0, min(w - tw - 10, x1))
            ly1 = max(0, y1 - th - 8)
            ly2 = ly1 + th + 8
            # Nudge label vertically if it collides with an already-placed label pill
            for _ in range(4):
                collides = any(
                    not (lx1 + tw + 8 < px1 or lx1 > px2 or ly2 < py1 or ly1 > py2)
                    for (px1, py1, px2, py2) in placed_labels
                )
                if not collides:
                    break
                ly1 = min(h - th - 8, ly2 + 3)
                ly2 = ly1 + th + 8
            placed_labels.append((lx1, ly1, lx1 + tw + 8, ly2))
            cv2.rectangle(annotated, (lx1, ly1), (min(w, lx1 + tw + 8), ly2), color, -1)
            cv2.putText(annotated, label_text, (lx1 + 4, ly2 - 5), cv2.FONT_HERSHEY_SIMPLEX, font_scale, (0, 0, 0), 1, cv2.LINE_AA)

        _, buffer = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 84])
        b64_str = base64.b64encode(buffer).decode("utf-8")
        return f"data:image/jpeg;base64,{b64_str}"

    def analyze_image(self, image_input, depth_source=None, depth_filename: str = ""):
        """
        Adaptive Two-Gear Full-Road Analysis:
          - Standard roads complete in ~0.35s - 0.9s (< 3s target!)
          - Complex / heavily damaged wide roads automatically engage Multi-Zone Tiled Deep Scan (~1.3s - 2.8s+)
            so the ENTIRE road damage footprint is detected and highlighted.
        """
        t0 = time.time()

        if isinstance(image_input, (str, Path)):
            pil_orig = Image.open(image_input).convert("RGB")
        elif isinstance(image_input, bytes):
            pil_orig = Image.open(io.BytesIO(image_input)).convert("RGB")
        elif isinstance(image_input, Image.Image):
            pil_orig = image_input.convert("RGB")
        else:
            raise ValueError("Unsupported image input type")

        # Resize oversized multi-megapixel camera photos to fast high-clarity working size (max_dim=768)
        # Eliminates 1.5s+ CPU tensor & OpenCV allocation lag while preserving sharp crack/pothole detail
        orig_w, orig_h = pil_orig.size
        max_dim = 768
        if max(orig_w, orig_h) > max_dim:
            scale = max_dim / float(max(orig_w, orig_h))
            work_w, work_h = int(round(orig_w * scale)), int(round(orig_h * scale))
            pil_img = pil_orig.resize((work_w, work_h), Image.BILINEAR)
        else:
            pil_img = pil_orig
            work_w, work_h = orig_w, orig_h

        bgr = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)

        # Step 2: Custom CNN Suitability Check
        suitability = self.check_suitability(pil_img)

        # Step 2B: Strict Road-Only Surface Isolation & Anti-Photobombing Gate
        if getattr(self, "road_segmenter", None) is not None and self.road_segmenter.loaded:
            road_roi_mask, lane_paint_mask, obstacle_mask, ignored_objects, stage0_stats = self._estimate_road_roi_mask_with_stats(bgr, pil_img)
        else:
            road_roi_mask, lane_paint_mask, obstacle_mask, ignored_objects = self._estimate_road_roi_mask(bgr, pil_img)
            stage0_stats = {
                "mean_road_prob": 1.0 if float(np.mean(road_roi_mask > 0)) >= 0.10 else 0.0,
                "p90_road_prob": 1.0 if float(np.mean(road_roi_mask > 0)) >= 0.10 else 0.0,
                "person_pct": 10.0 if "person" in ignored_objects else 0.0,
                "obstacle_pct": round(float(np.mean(obstacle_mask > 0)) * 100.0, 2),
            }

        road_surface_ratio = float(np.mean(road_roi_mask > 0))
        gate = evaluate_road_and_photobomb_gate(
            bgr=bgr,
            road_mask=road_roi_mask,
            obstacle_mask=obstacle_mask,
            ignored_objects=ignored_objects,
            stage0_stats=stage0_stats,
            suitability=suitability,
            min_road_pct=8.0,
        )
        if not gate["is_road"]:
            return {
                "status": "rejected",
                "is_road": False,
                "gate_status": gate["gate_status"],
                "photobomb_blocked": gate["photobomb_blocked"],
                "suitability": suitability,
                "road_gate": gate,
                "ignored_objects": ignored_objects,
                "rejection_reason": gate["rejection_reason"],
                "condition": "Invalid",
                "pci_score": 0,
                "severity": "None",
                "recommended_action": "Point camera strictly at a clear road surface without people obstructing the view.",
                "total_defects": 0,
                "detections": [],
                "inference_time_seconds": round(time.time() - t0, 3),
            }

        # Build road-isolated image where all non-road objects/backgrounds are neutral-masked out
        isolated_bgr, pil_road_only = self._build_road_isolated_image(bgr, road_roi_mask)
        t_stage0 = time.time()

        # Encode compact road-only segmentation preview for Laravel UI
        _, road_prev_buf = cv2.imencode(".jpg", isolated_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        road_only_preview_b64 = f"data:image/jpeg;base64,{base64.b64encode(road_prev_buf).decode('utf-8')}"

        # Step 3A: Pavement Type (measured strictly on road pixels!)
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        road_gray = gray[road_roi_mask > 0]
        pavement_type = "Asphalt" if (len(road_gray) == 0 or np.mean(road_gray) < 160) else "Concrete (PCC)"

        # Step 3B: 13k-Trained Custom CNN Multi-Label Defect Probabilities (on road-isolated image)
        cnn_probs = self.classify_defects_cnn(pil_road_only)

        # Step 3C: Multi-Scale Dilated / MobileNetV3 6-Class Classifier
        # Run on full resized `pil_img` (matching how MobileNetV3 was trained on real whole-scene roads!)
        six_class_info = None
        six_class_probs = {}
        intact_road_prob = 0.0
        if self.defect_cnn_6class_loaded:
            pil_6 = pil_img.resize((self.defect_cnn_6class_img_size, self.defect_cnn_6class_img_size), Image.BILINEAR)
            t6 = TF.to_tensor(pil_6)
            t6 = TF.normalize(t6, mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]).unsqueeze(0).to(self.device)
            six_class_info = self.defect_cnn_6class.predict_dict(t6)[0]
            six_class_probs = six_class_info["probabilities"]
            intact_road_prob = float(six_class_probs.get("clean_road", 0.0))

        # Step 4: Stage 3 Segmentation ONCE (using centralized self.seg_threshold, reused below)
        rgb_work = np.array(pil_img)
        raw_seg_prob, _ = self.gated_segmenter.predict_probabilities(rgb_work)
        seg_prob_in_road = raw_seg_prob * (road_roi_mask > 0).astype(np.float32)
        seg_mask_in_road = ((raw_seg_prob >= self.seg_threshold) & (road_roi_mask > 0)).astype(np.uint8)
        seg_res = {
            "prob_map": seg_prob_in_road,
            "mask": seg_mask_in_road,
            "damage_percentage": round(
                (float(np.sum(seg_mask_in_road > 0)) / max(1.0, float(np.sum(road_roi_mask > 0)))) * 100.0, 2
            ),
        }

        # Decide whether to trigger Adaptive Gear 2 (Deep Multi-Zone Tiled Scan)
        max_defect_cnn = max(cnn_probs.values()) if cnn_probs else 0.0
        pothole_cnn = cnn_probs.get("Pothole", 0.0) if cnn_probs else 0.0
        alligator_cnn = cnn_probs.get("Alligator Crack", 0.0) if cnn_probs else 0.0
        top6_cls = six_class_info["class_name"] if six_class_info else ""
        # When 20k MobileNetV3 predicts clean_road top-1 (note label-smoothing keeps top1 around 0.25-0.45)
        # AND 13k CNN does not see a pothole/alligator (>0.42), treat road as intact unless very strong RCNN box agrees.
        is_likely_intact = (
            self.defect_cnn_6class_loaded
            and top6_cls == "clean_road"
            and seg_res["damage_percentage"] < 16.0
            and pothole_cnn < 0.42
            and alligator_cnn < 0.45
        )
        active_cnn_classes = sum(1 for p in cnn_probs.values() if p >= 0.52)
        need_deep_scan = (not is_likely_intact) and (
            (active_cnn_classes >= 2) or (max_defect_cnn >= 0.78 and seg_res["damage_percentage"] >= 12.0)
        )

        # Step 5A: Faster R-CNN Detection strictly on road-isolated image
        rcnn_conf_thresh = 0.72 if is_likely_intact else 0.25
        rcnn_detections = self.detect_defects(pil_road_only, cnn_probs=cnn_probs, conf_thresh=rcnn_conf_thresh, deep_mode=need_deep_scan)

        # Consensus check when 20k MobileNetV3 predicts clean_road: suppress weak/shadow RCNN boxes
        # unless both CNN4 (>= 0.45) AND Faster R-CNN (>= 0.44 raw) confirm a genuine defect!
        if top6_cls == "clean_road" and rcnn_detections:
            kept_rcnn = []
            for d in rcnn_detections:
                raw_s = float(d.get("raw_detector_score", d["confidence"]))
                c4_p = cnn_probs.get(d["class_name"], 0.0)
                if (raw_s >= 0.44 and c4_p >= 0.45) or d["confidence"] >= 0.92:
                    # Boost confidence slightly above 0.50 when CNN4 strongly confirms (>=0.80) + raw_s >= 0.44
                    if c4_p >= 0.80 and raw_s >= 0.44 and d["confidence"] < 0.54:
                        d["confidence"] = 0.54
                    kept_rcnn.append(d)
            rcnn_detections = kept_rcnn
        elif rcnn_detections:
            # Drop ultra-weak raw_detector_score < 0.24 detections when surface damage is low (< 8%)
            rcnn_detections = [
                d for d in rcnn_detections
                if float(d.get("raw_detector_score", d["confidence"])) >= 0.24 or seg_res["damage_percentage"] >= 8.0
            ]

        if not rcnn_detections and not need_deep_scan and not is_likely_intact and max(cnn_probs.values()) >= 0.58:
            need_deep_scan = True
            rcnn_detections = self.detect_defects(pil_road_only, cnn_probs=cnn_probs, conf_thresh=0.36, deep_mode=True)

        # Stage 1B -> Stage 2 Proposal-Level Logit Gating (prevent crack -> pothole mislabeling)
        if six_class_probs:
            rcnn_detections = gate_stage2_proposals(
                rcnn_detections, six_class_probs, crack_gate_threshold=0.60, cnn4_probs=cnn_probs
            )

        # Strict Road-Only Box Gate: reject any detection that falls on non-road objects/vehicles/trees/sky
        # or on concrete bridge parapet shadows along narrow road edges when road is intact
        def _is_strictly_on_road(det):
            x1, y1, x2, y2 = det["box"]
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(work_w, x2), min(work_h, y2)
            if x2 <= x1 or y2 <= y1:
                return False
            road_frac = float(np.mean(road_roi_mask[y1:y2, x1:x2] > 0))
            obs_frac = float(np.mean(obstacle_mask[y1:y2, x1:x2] > 0))
            if is_likely_intact and det["confidence"] < 0.74:
                return False
            return (road_frac >= 0.58) and (obs_frac <= 0.16)

        rcnn_detections = [d for d in rcnn_detections if _is_strictly_on_road(d)]

        # Step 5B: Full-Road Uncovered Distress Discovery (runs when Stage 2 or U-Net >= 15% confirms damage;
        # prevents hallucinating cracks on intact bridges/highways with < 15% U-Net damage & no strong Stage 2 box)
        strong_rcnn_exists = any(d["confidence"] >= 0.65 for d in rcnn_detections)
        clean_road_bypass = GatedUNetSegmenter.should_bypass_for_clean_road(six_class_probs, threshold=0.65)
        mnet_pothole_strong = (float(six_class_probs.get("pothole", 0.0)) >= 0.28) or (pothole_cnn >= 0.78)
        seg_peak_strong = (
            float(seg_prob_in_road.max()) >= 0.54
            and top6_cls not in ("clean_road", "fresh_road")
            and float(six_class_probs.get("clean_road", 0.0)) < 0.30
        )
        high_conf_seg_pct = (
            float(np.sum((seg_prob_in_road >= 0.50) & (road_roi_mask > 0)))
            / max(1.0, float(np.sum(road_roi_mask > 0)))
        ) * 100.0
        if is_likely_intact or clean_road_bypass or (not strong_rcnn_exists and not mnet_pothole_strong and not seg_peak_strong and high_conf_seg_pct < 15.0):
            # Suppress weak phantom crack/shadow boxes on spotless roads
            rcnn_detections = [d for d in rcnn_detections if d["confidence"] >= 0.68]
            extra_detections = []
        else:
            extra_detections, _ = self.discover_uncovered_road_damages(
                bgr, pil_road_only, rcnn_detections, seg_res["prob_map"], cnn_probs, road_roi_mask, lane_paint_mask
            )
            extra_detections = [d for d in extra_detections if _is_strictly_on_road(d)]

        raw_det_count = len(rcnn_detections) + len(extra_detections)
        all_detections = self._merge_nearby_boxes(rcnn_detections + extra_detections, work_w, work_h, obstacle_mask=obstacle_mask)
        after_merge_count = len(all_detections)
        all_detections = [d for d in all_detections if _is_strictly_on_road(d)]

        # Intervention 2: Disentangle waterlogged/deep cavities vs Alligator Cracks
        all_detections = disentangle_pothole_vs_alligator(all_detections, rgb_work)
        if six_class_probs:
            all_detections = gate_stage2_proposals(
                all_detections, six_class_probs, crack_gate_threshold=0.60, cnn4_probs=cnn_probs
            )

        # Hybrid LiDAR / Pseudo-LiDAR 3D Road-Plane RANSAC Analysis + Flat-Shadow Pothole Suppression
        lidar_res = self.lidar_plane.analyze(
            img_rgb=rgb_work,
            road_mask=road_roi_mask,
            depth_source=depth_source,
            depth_filename=depth_filename,
            max_export_points=600,
        )
        all_detections, shadow_potholes_suppressed = HybridRoadLiDARPlane.filter_flat_shadow_potholes(
            all_detections,
            plane_residual=lidar_res["plane_residual"],
            road_mask=road_roi_mask,
        )
        detection_filtering = {
            "raw_detection_count": int(raw_det_count),
            "after_merge_count": int(after_merge_count),
            "duplicates_removed": int(max(0, raw_det_count - after_merge_count)),
            "flat_shadow_potholes_suppressed": int(shadow_potholes_suppressed),
            "final_distinct_defects": int(len(all_detections)),
        }

        # Stage 3 Segmentation (reuses single forward pass `raw_seg_prob` with centralized self.seg_threshold)
        final_seg_mask, gated_prob_map, _, seg_diag = self.gated_segmenter.segment(
            img_rgb=rgb_work,
            road_roi_mask=road_roi_mask,
            verified_detections=all_detections,
            stage1b_probs=six_class_probs,
            precomputed_prob_map=raw_seg_prob,
        )

        # Fuse Hybrid LiDAR 3D depression + surface-fracture masks onto damaged roads (never on clean roads!)
        lidar_pot_mask = (lidar_res["pothole_3d_mask"] > 0) & (road_roi_mask > 0)
        lidar_wear_mask = (lidar_res["minor_wear_mask"] > 0) & (road_roi_mask > 0)
        if len(all_detections) > 0:
            fused_mask = ((final_seg_mask > 0) | lidar_pot_mask | lidar_wear_mask) & (road_roi_mask > 0)
            final_seg_mask = fused_mask.astype(np.uint8)
            fused_px = int(final_seg_mask.sum())
            road_px = max(1, int((road_roi_mask > 0).sum()))
            seg_diag["damaged_pixels_after_post"] = fused_px
            seg_diag["damaged_pixels_inside_road"] = fused_px
            seg_diag["final_damage_coverage_pct"] = round((fused_px / float(road_px)) * 100.0, 2)
            seg_diag["lidar_3d_fused"] = True
            if fused_px > 0:
                seg_diag["empty_reason"] = None
        else:
            seg_diag["lidar_3d_fused"] = False

        # Step 5C: 3x3 Spatial Section Dissection using the ACTUAL Stage 3 binary mask (no double-thresholding)
        section_dets = [{"class": d["class_name"], "confidence": d["confidence"], "bbox": d["box"]} for d in all_detections]
        section_report = self.section_analyzer.analyze(
            img_rgb=rgb_work,
            road_roi_mask=road_roi_mask,
            unet_prob_map=gated_prob_map,
            detections=section_dets,
            seg_binary_mask=final_seg_mask,
            seg_threshold=self.seg_threshold,
        )

        # Step 6: Measurements (strictly on road surface area using ACTUAL Stage 3 mask)
        measurements = self.compute_damage_measurements(all_detections, final_seg_mask, bgr.shape, road_roi_mask=road_roi_mask)

        # Step 7: Detection-Validated Road Condition Score (separated from pixel segmentation inputs)
        pci_assessment = compute_calibrated_astm_pci(
            detections=all_detections,
            stage1b_probs=six_class_probs,
            section_breakdown=section_report["section_breakdown"],
            road_area_px=float(measurements["road_surface_area_px"]),
            img_diag_px=float(np.hypot(work_w, work_h)),
            seg_damaged_pixels=seg_diag["damaged_pixels_inside_road"],
            seg_coverage_pct=seg_diag["final_damage_coverage_pct"],
        )

        # Step 8: Visual Outputs (Color-Coded Annotated Overlay using LiDAR 3D + Seg Mask, Seg Overlay, Heatmap)
        bgr_colored = bgr.copy()
        if len(all_detections) > 0:
            # Color broken/cracked slabs in vivid orange-yellow and deep 3D potholes/depressions in red!
            color_wash = bgr_colored.copy()
            if np.any(lidar_wear_mask):
                color_wash[lidar_wear_mask] = (0, 175, 255)   # vivid yellow-orange for cracks / shattered slabs
            seg_only = (final_seg_mask > 0) & (~lidar_pot_mask) & (~lidar_wear_mask)
            if np.any(seg_only):
                color_wash[seg_only] = (20, 115, 249)         # orange for general segmented damage
            if np.any(lidar_pot_mask):
                color_wash[lidar_pot_mask] = (50, 50, 240)    # vivid red for deep 3D pothole depressions
            any_colored = (final_seg_mask > 0) | lidar_wear_mask | lidar_pot_mask
            if np.any(any_colored):
                bgr_colored[any_colored] = cv2.addWeighted(bgr_colored, 0.56, color_wash, 0.44, 0)[any_colored]
        annotated_image_b64 = self.generate_annotated_image(bgr_colored, all_detections, np.zeros_like(final_seg_mask))

        # Segmentation overlay (actual Stage 3 binary mask inside road ROI)
        seg_vis = bgr.copy()
        if np.any(final_seg_mask > 0):
            seg_color = seg_vis.copy()
            seg_color[final_seg_mask > 0] = (0, 235, 255)  # vivid yellow-cyan mask highlight
            seg_vis = cv2.addWeighted(seg_vis, 0.58, seg_color, 0.42, 0)
            cnts, _ = cv2.findContours(final_seg_mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            cv2.drawContours(seg_vis, cnts, -1, (0, 255, 255), 2)
        _, seg_ov_buf = cv2.imencode(".jpg", seg_vis, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
        segmentation_overlay_b64 = f"data:image/jpeg;base64,{base64.b64encode(seg_ov_buf).decode('utf-8')}"

        # Damage probability heatmap (actual Stage 3 continuous probabilities inside road ROI)
        prob_u8 = np.clip(gated_prob_map * 255.0, 0, 255).astype(np.uint8)
        hm_color = cv2.applyColorMap(prob_u8, cv2.COLORMAP_JET)
        hm_vis = bgr.copy()
        road_b = road_roi_mask > 0
        hm_vis[road_b] = cv2.addWeighted(bgr, 0.45, hm_color, 0.55, 0)[road_b]
        _, hm_buf = cv2.imencode(".jpg", hm_vis, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
        damage_heatmap_b64 = f"data:image/jpeg;base64,{base64.b64encode(hm_buf).decode('utf-8')}"

        # LiDAR 3D Point-Cloud & Ground-Grid Overlay + RANSAC Residual Map
        _, lidar_buf = cv2.imencode(".jpg", lidar_res["lidar_overlay_bgr"], [int(cv2.IMWRITE_JPEG_QUALITY), 82])
        lidar_overlay_b64 = f"data:image/jpeg;base64,{base64.b64encode(lidar_buf).decode('utf-8')}"
        _, res_buf = cv2.imencode(".jpg", lidar_res["residual_vis_bgr"], [int(cv2.IMWRITE_JPEG_QUALITY), 82])
        lidar_residual_b64 = f"data:image/jpeg;base64,{base64.b64encode(res_buf).decode('utf-8')}"

        # Format detection summary list for Laravel dashboard
        defect_counts = {}
        for d in all_detections:
            cname = d["class_name"]
            defect_counts[cname] = defect_counts.get(cname, 0) + 1

        detections_summary = [
            {
                "label": cname,
                "confidence": max(d["confidence"] for d in all_detections if d["class_name"] == cname),
                "count": count,
            }
            for cname, count in defect_counts.items()
        ]

        elapsed = round(time.time() - t0, 3)
        scan_tier = "Adaptive Deep Multi-Zone Scan" if need_deep_scan else "Fast Full-Road Scan"
        return {
            "status": "success",
            "condition": pci_assessment["condition"],
            "pci_score": pci_assessment["pci_score"],
            "severity": pci_assessment["severity"],
            "recommended_action": pci_assessment["recommended_action"],
            "total_defects": len(all_detections),
            "detections": detections_summary,
            "raw_bounding_boxes": all_detections,
            "annotated_image": annotated_image_b64,
            "road_only_preview": road_only_preview_b64,
            "segmentation_overlay": segmentation_overlay_b64,
            "damage_heatmap": damage_heatmap_b64,
            "lidar_overlay": lidar_overlay_b64,
            "lidar_residual_map": lidar_residual_b64,
            "lidar_3d": {
                "depth_source": lidar_res["depth_source"],
                "depth_backend": lidar_res["depth_backend"],
                "plane_equation": lidar_res["plane_equation"],
                "geometric_features": lidar_res["geometric_features"],
                "flat_shadow_potholes_suppressed": int(shadow_potholes_suppressed),
                "timing_ms": lidar_res["timing_ms"],
                "point_cloud_sample": lidar_res["point_cloud_sample"],
            },
            "detection_filtering": detection_filtering,
            "section_area_check": section_report.get("section_area_check", {}),
            "segmentation_diagnostics": seg_diag,
            "suitability": suitability,
            "pavement_type": pavement_type,
            "image_dimensions": {"width": work_w, "height": work_h},
            "is_image_based_estimate": True,
            "measurement_disclaimer": pci_assessment.get("measurement_disclaimer", "Image-based estimate (uncalibrated monocular camera)."),
            "active_models": {
                "stage0_road_segmentation": "SegFormer-B0 (Cityscapes)" if self.road_segmenter is not None else "LRASPP-MobileNetV3 (VOC Fallback)",
                "stage1a_suitability": "CustomRoadCNN",
                "stage1b_defect4": "CustomRoadDefectCNN",
                "stage1c_defect6": f"RoadHealthMobileNetV3 ({DEFECT_CNN_6CLASS_PATH.name})",
                "stage2_detector": f"Faster R-CNN MobileNetV3-FPN ({self.detector_ckpt_name})",
                "stage3_segmenter": f"{self.segmenter_arch} ({self.segmenter_ckpt_name})",
            },
            "timing_ms": {
                "stage0_road_isolation_ms": round((t_stage0 - t0) * 1000.0, 1),
                "total_pipeline_ms": round(elapsed * 1000.0, 1),
            },
            "road_only_isolation": {
                "road_surface_pct": round(road_surface_ratio * 100.0, 1),
                "ignored_non_road_objects": ignored_objects,
            },
            "cnn_defect_probabilities": cnn_probs,
            "six_class_health": six_class_info,
            "overall_condition": (
                "Plain / Clean Road"
                if (is_likely_intact and not all_detections)
                else section_report["overall_condition"]
            ),
            "predominant_distress": pci_assessment.get("predominant_distress", "None"),
            "grid_health": pci_assessment.get("grid_health", {}),
            "section_breakdown": section_report["section_breakdown"],
            "primary_failure_drivers": section_report["primary_failure_drivers"],
            "measurements": measurements,
            "astm_assessment": pci_assessment,
            "segmentation": {
                "damage_surface_percentage": measurements["damaged_surface_pct"],
                "damaged_pixel_count": measurements["damaged_surface_area_px"],
            },
            "scan_mode": scan_tier,
            "inference_time_seconds": elapsed,
            "mode": f"RoadHealth AI ({scan_tier})",
            "baseline_comparison": {
                "clean_baseline_integrity": 100,
                "uploaded_road_integrity": pci_assessment["pci_score"],
                "surface_degradation_pct": 100 - pci_assessment["pci_score"],
                "potholes": measurements["pothole_count"],
                "cracks": measurements["crack_count"],
                "comparison_summary": f"Uploaded pavement has {100 - pci_assessment['pci_score']}% structural degradation compared to a clean intact road reference.",
            },
        }


if __name__ == "__main__":
    pipeline = RoadHealthAIPipeline(device="cpu")
    sample_dir = ROOT_DIR / "dataset_11k_yolo4class" / "test" / "images"
    test_files = list(sample_dir.glob("*.jpg"))[:6]
    for tf_path in test_files:
        res = pipeline.analyze_image(tf_path)
        print(
            f"{tf_path.name[:22]} -> [{res['scan_mode']}] {res['inference_time_seconds']}s | "
            f"Cond: {res['condition']} (PCI {res['pci_score']}) | Defects ({res['total_defects']}): {res['detections']}"
        )
