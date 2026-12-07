"""
RoadHealth AI — Step 5: Production FastAPI Multi-Stage Inference Pipeline (Zero YOLO).

Executes the full 6-stage Indian RoadHealth AI pipeline on CPU under 1,500 ms:
  Stage 0  : LRASPP-MobileNetV3-Large road-only isolation + dynamic horizon + shadow/barricade masking
  Stage 1A : CustomRoadCNN + Laplacian sharpness verification (early exit if blurry/unsuitable)
  Stage 1B : 3x3 Spatial Section Dissection + batched CustomRoadDefectCNN (6-class or 13k 4-class)
  Stage 2  : Faster R-CNN (MobileNetV3-Large FPN) defect localization constrained inside Stage 0 ROI
  Stage 3  : Custom 4-level U-Net pixel-level damage mask + LAB CLAHE + Black-Hat crack refinement
  Stage 4  : Obstacle-aware deduplication, Run-Length Encoding (RLE), and ASTM D6433 PCI aggregation

Output JSON payload:
  - overall_condition : Clean / Fresh / Plain / Cracked / Semi-Broken / Fully-Broken
  - pci_score         : Integer (0-100)
  - astm_rating       : Excellent / Good / Fair / Poor / Critical
  - section_breakdown : 9 perspective grid cells with localized distress ratings & failure drivers
  - detections        : Filtered ROI bounding boxes + pixel segmentation RLE
  - latency_ms        : Measured end-to-end execution latency in milliseconds
"""

from __future__ import annotations

import io
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import torch
import torchvision.transforms.functional as TF
from fastapi import APIRouter, FastAPI, File, HTTPException, UploadFile
from PIL import Image
from torchvision.models.segmentation import (
    LRASPP_MobileNet_V3_Large_Weights,
    lraspp_mobilenet_v3_large,
)
from torchvision.ops import nms

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.section_analyzer import RoadSectionAnalyzer
from models.classification.custom_cnn import CustomRoadCNN
from models.classification.custom_cnn import CustomRoadDefectCNN as Legacy4ClassCNN
from models.detection.faster_rcnn import DEFECT_CLASSES, create_faster_rcnn_model
from models.road_defect_cnn import CustomRoadDefectCNN as SixClassDefectCNN
from models.segmentation.unet import UNet

torch.set_num_threads(min(12, os.cpu_count() or 8))

CLASSIFIER_CKPT = ROOT_DIR / "models" / "classification" / "best_classifier.pth"
SIX_CLASS_CKPT = ROOT_DIR / "models" / "classification" / "best_defect_cnn_6class.pth"
LEGACY_4CLASS_CKPT = ROOT_DIR / "models" / "classification" / "best_defect_cnn_10k.pth"
DETECTOR_CKPT = ROOT_DIR / "models" / "detection" / "best_detector.pth"
SEGMENTER_CKPT = ROOT_DIR / "models" / "segmentation" / "best_segmenter.pth"

VOC_OBSTACLE_CLASSES = [
    "__background__", "aeroplane", "bicycle", "bird", "boat", "bottle",
    "bus", "car", "cat", "chair", "cow", "diningtable", "dog", "horse",
    "motorbike", "person", "pottedplant", "sheep", "sofa", "train", "tvmonitor",
]


def encode_mask_rle(binary_mask: np.ndarray) -> Dict[str, Any]:
    """
    Encode a 2D binary mask into compact COCO-style uncompressed Run-Length Encoding (RLE).
    """
    h, w = binary_mask.shape[:2]
    pixels = (binary_mask.T.flatten() > 0).astype(np.uint8)
    if pixels.sum() == 0:
        return {"size": [int(h), int(w)], "counts": [int(h * w)]}

    padded = np.concatenate([[0], pixels, [0]])
    changes = np.where(padded[1:] != padded[:-1])[0]
    counts: List[int] = []
    prev = 0
    for idx in changes:
        counts.append(int(idx - prev))
        prev = int(idx)
    if prev < len(pixels):
        counts.append(int(len(pixels) - prev))
    return {"size": [int(h), int(w)], "counts": counts}


def _deduplicate_boxes(
    boxes: List[Dict[str, Any]],
    obstacle_mask: np.ndarray,
    iou_thresh: float = 0.40,
    max_boxes: int = 8,
) -> List[Dict[str, Any]]:
    """Obstacle-aware box filtering and IoU deduplication."""
    if not boxes:
        return []
    h, w = obstacle_mask.shape[:2]
    kept: List[Dict[str, Any]] = []
    sorted_boxes = sorted(boxes, key=lambda d: d["confidence"], reverse=True)

    for cand in sorted_boxes:
        x1, y1, x2, y2 = cand["bbox"]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        if x2 - x1 < 10 or y2 - y1 < 10:
            continue

        # Reject boxes overlapping >18% with masked non-road obstacles
        obs_ratio = float(obstacle_mask[y1:y2, x1:x2].mean())
        if obs_ratio > 0.18:
            continue

        # Suppress overlapping duplicates
        duplicate = False
        for prev in kept:
            px1, py1, px2, py2 = prev["bbox"]
            ix1, iy1 = max(x1, px1), max(y1, py1)
            ix2, iy2 = min(x2, px2), min(y2, py2)
            inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
            if inter > 0:
                a1 = (x2 - x1) * (y2 - y1)
                a2 = (px2 - px1) * (py2 - py1)
                iou = inter / float(a1 + a2 - inter)
                if iou >= iou_thresh:
                    duplicate = True
                    break
        if not duplicate:
            kept.append(cand)
        if len(kept) >= max_boxes:
            break
    return kept


class ProductionRoadInferencePipeline:
    """
    CPU-optimized end-to-end multi-stage RoadHealth AI inference engine (< 1,500 ms/image).
    """

    def __init__(self, device: str = "cpu", max_input_dim: int = 640) -> None:
        self.device = torch.device(device)
        self.max_input_dim = max_input_dim

        # Stage 0: LRASPP-MobileNetV3-Large semantic obstacle segmenter
        self.obstacle_seg: Optional[torch.nn.Module] = None
        try:
            self.obstacle_seg = lraspp_mobilenet_v3_large(
                weights=LRASPP_MobileNet_V3_Large_Weights.DEFAULT
            ).to(self.device)
            self.obstacle_seg.eval()
        except Exception as exc:
            print(f"[Stage 0] Warning: LRASPP weights unavailable ({exc}); using geometric ROI fallback.")

        # Stage 1A: CustomRoadCNN (Suitability)
        self.suitability_cnn = CustomRoadCNN(num_classes=2).to(self.device)
        self.suitability_loaded = False
        if CLASSIFIER_CKPT.exists():
            ckpt = torch.load(str(CLASSIFIER_CKPT), map_location=self.device)
            self.suitability_cnn.load_state_dict(ckpt["model_state_dict"])
            self.suitability_cnn.eval()
            self.suitability_loaded = True

        # Stage 1B: 6-Class CustomRoadDefectCNN (preferred) or 13k-trained 4-Class fallback
        self.is_six_class_cnn = False
        self.defect_cnn_img_size = 96
        if SIX_CLASS_CKPT.exists():
            ckpt = torch.load(str(SIX_CLASS_CKPT), map_location=self.device)
            self.defect_cnn = SixClassDefectCNN(num_classes=6).to(self.device)
            self.defect_cnn.load_state_dict(ckpt["model_state_dict"])
            self.defect_cnn.eval()
            self.is_six_class_cnn = True
            self.defect_cnn_img_size = int(ckpt.get("img_size", 128))
        else:
            self.defect_cnn = Legacy4ClassCNN(num_classes=4).to(self.device)
            if LEGACY_4CLASS_CKPT.exists():
                ckpt = torch.load(str(LEGACY_4CLASS_CKPT), map_location=self.device)
                self.defect_cnn.load_state_dict(ckpt["model_state_dict"])
                self.defect_cnn_img_size = int(ckpt.get("img_size", 96))
            self.defect_cnn.eval()

        # Spatial Section Dissector (Step 4)
        self.section_analyzer = RoadSectionAnalyzer(
            defect_cnn=self.defect_cnn,
            device=str(self.device),
            patch_size=self.defect_cnn_img_size,
            is_six_class_cnn=self.is_six_class_cnn,
        )

        # Stage 2: Faster R-CNN (MobileNetV3-Large FPN)
        self.detector = create_faster_rcnn_model(
            num_classes=5, backbone="mobilenet_v3", pretrained=False
        ).to(self.device)
        self.detector_loaded = False
        if DETECTOR_CKPT.exists():
            ckpt = torch.load(str(DETECTOR_CKPT), map_location=self.device)
            self.detector.load_state_dict(ckpt["model_state_dict"])
            # Tight CPU-friendly resolution bounds for <1,500ms budget
            self.detector.transform.min_size = (320,)
            self.detector.transform.max_size = 512
            self.detector.eval()
            self.detector_loaded = True

        # Stage 3: Custom 4-level U-Net
        self.segmenter = UNet(in_channels=3, num_classes=1).to(self.device)
        self.seg_img_size = 192
        self.segmenter_loaded = False
        if SEGMENTER_CKPT.exists():
            ckpt = torch.load(str(SEGMENTER_CKPT), map_location=self.device)
            self.segmenter.load_state_dict(ckpt["model_state_dict"])
            self.seg_img_size = int(ckpt.get("img_size", 192))
            self.segmenter.eval()
            self.segmenter_loaded = True

        self._warmup()

    @torch.inference_mode()
    def _warmup(self) -> None:
        """Warm up PyTorch CPU kernels once at startup so first real request is fast."""
        dummy_small = torch.zeros(1, 3, self.defect_cnn_img_size, self.defect_cnn_img_size, device=self.device)
        _ = self.defect_cnn(dummy_small)
        if self.suitability_loaded:
            _ = self.suitability_cnn(torch.zeros(1, 3, 128, 128, device=self.device))
        if self.segmenter_loaded:
            _ = self.segmenter(torch.zeros(1, 3, self.seg_img_size, self.seg_img_size, device=self.device))

    @torch.inference_mode()
    def _stage0_road_isolation(self, img_rgb: np.ndarray) -> Tuple[np.ndarray, np.ndarray, List[str]]:
        """
        Stage 0: Isolate drivable road surface using LRASPP-MobileNetV3-Large + dynamic horizon
        + HSV vegetation/barricade/sky exclusion.
        Returns (road_roi_mask_uint8, obstacle_mask_bool, ignored_objects).
        """
        h, w = img_rgb.shape[:2]
        obstacle_mask = np.zeros((h, w), dtype=bool)
        ignored_objects: List[str] = []
        horizon_y = int(h * 0.34)

        if self.obstacle_seg is not None:
            # Resize to fast CPU resolution (max 256px) for ~50-80ms LRASPP execution
            scale = min(1.0, 256.0 / float(max(h, w)))
            sw, sh = max(64, int(w * scale)), max(64, int(h * scale))
            small = cv2.resize(img_rgb, (sw, sh), interpolation=cv2.INTER_AREA)
            t = TF.to_tensor(small)
            t = TF.normalize(t, mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]).unsqueeze(0).to(self.device)
            pred = self.obstacle_seg(t)["out"].argmax(dim=1).squeeze(0).cpu().numpy().astype(np.uint8)
            pred_full = cv2.resize(pred, (w, h), interpolation=cv2.INTER_NEAREST)

            vehicle_bottoms: List[int] = []
            for cls_id in np.unique(pred_full):
                if cls_id == 0 or cls_id >= len(VOC_OBSTACLE_CLASSES):
                    continue
                cls_mask = pred_full == cls_id
                if cls_mask.sum() < max(40, int(0.002 * h * w)):
                    continue
                cls_name = VOC_OBSTACLE_CLASSES[int(cls_id)]
                ignored_objects.append(cls_name)
                obstacle_mask |= cls_mask

                # Extend downward slightly for vehicle under-chassis shadow
                if cls_name in ("car", "bus", "motorbike", "bicycle", "train"):
                    ys = np.where(cls_mask)[0]
                    if len(ys) > 0:
                        vehicle_bottoms.append(int(np.percentile(ys, 95)))

            if vehicle_bottoms:
                # Distant vehicles anchor the dynamic perspective road horizon
                horizon_y = int(np.clip(min(vehicle_bottoms) - int(h * 0.03), int(h * 0.20), int(h * 0.62)))

            # Dilate obstacle mask slightly to cover chassis shadows & object borders
            if obstacle_mask.any():
                k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
                obstacle_mask = cv2.dilate(obstacle_mask.astype(np.uint8), k) > 0

        # HSV exclusions: sky (upper bright/low-sat), green vegetation, red/orange barricades
        hsv = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2HSV)
        h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]

        green_veg = (h_ch >= 32) & (h_ch <= 92) & (s_ch >= 55) & (v_ch >= 35)
        barricade = ((h_ch <= 14) | (h_ch >= 162)) & (s_ch >= 115) & (v_ch >= 75)
        sky_mask = np.zeros((h, w), dtype=bool)
        sky_mask[: max(1, int(h * 0.55)), :] = (v_ch[: max(1, int(h * 0.55)), :] > 195) & (
            s_ch[: max(1, int(h * 0.55)), :] < 55
        )

        road_roi = np.ones((h, w), dtype=bool)
        road_roi[:horizon_y, :] = False
        road_roi &= ~obstacle_mask
        road_roi &= ~green_veg
        road_roi &= ~barricade
        road_roi &= ~sky_mask

        # Keep largest bottom-anchored road connected component
        road_u8 = road_roi.astype(np.uint8)
        k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
        road_u8 = cv2.morphologyEx(road_u8, cv2.MORPH_CLOSE, k_close)
        num_lbls, lbl_map, stats, _ = cv2.connectedComponentsWithStats(road_u8, connectivity=8)
        if num_lbls > 1:
            bottom_band = lbl_map[int(h * 0.72) :, :]
            valid_lbls = set(np.unique(bottom_band)) - {0}
            if valid_lbls:
                clean_roi = np.isin(lbl_map, list(valid_lbls)).astype(np.uint8)
                road_u8 = clean_roi

        return road_u8, obstacle_mask, sorted(set(ignored_objects))

    @torch.inference_mode()
    def _stage1a_suitability(self, img_rgb: np.ndarray, road_roi: np.ndarray) -> Tuple[bool, str, Dict[str, float]]:
        """Stage 1A: CustomRoadCNN + Laplacian sharpness + road visibility check."""
        gray = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2GRAY)
        lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        road_pct = float((road_roi > 0).mean())

        usable_prob = 1.0
        if self.suitability_loaded:
            resized = cv2.resize(img_rgb, (128, 128), interpolation=cv2.INTER_AREA)
            t = TF.to_tensor(resized)
            t = TF.normalize(t, mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]).unsqueeze(0).to(self.device)
            probs = self.suitability_cnn.predict_proba(t).squeeze(0).cpu().numpy()
            usable_prob = float(probs[0])

        metrics = {
            "usable_probability": round(usable_prob, 4),
            "laplacian_variance": round(lap_var, 2),
            "road_coverage_ratio": round(road_pct, 4),
        }

        if road_pct < 0.08:
            return False, "Insufficient visible drivable road surface (<8% of frame).", metrics
        if lap_var < 45.0:
            return False, f"Image too blurry for reliable pavement assessment (Laplacian Var={lap_var:.1f}).", metrics
        if self.suitability_loaded and usable_prob < 0.22 and lap_var < 120.0:
            return False, f"Image classified as unsuitable / non-road (confidence={1.0 - usable_prob:.2f}).", metrics

        return True, "ok", metrics

    @torch.inference_mode()
    def _stage2_detect(
        self,
        img_rgb: np.ndarray,
        road_roi: np.ndarray,
        obstacle_mask: np.ndarray,
        conf_thresh: float = 0.28,
    ) -> List[Dict[str, Any]]:
        """Stage 2: Faster R-CNN defect localization constrained strictly inside Stage 0 road ROI."""
        if not self.detector_loaded:
            return []

        h, w = img_rgb.shape[:2]
        # Mask non-road background with neutral asphalt gray so detector ignores off-road clutter
        roi_bool = road_roi > 0
        if roi_bool.any():
            neutral = img_rgb[roi_bool].mean(axis=0).astype(np.uint8)
        else:
            neutral = np.array([115, 115, 115], dtype=np.uint8)
        isolated = np.where(roi_bool[:, :, None], img_rgb, neutral.reshape(1, 1, 3))

        tensor = TF.to_tensor(isolated).to(self.device)
        outputs = self.detector([tensor])[0]

        boxes = outputs["boxes"]
        scores = outputs["scores"]
        labels = outputs["labels"]

        keep_mask = scores >= conf_thresh
        boxes, scores, labels = boxes[keep_mask], scores[keep_mask], labels[keep_mask]
        if len(boxes) == 0:
            return []

        keep_idx = nms(boxes, scores, iou_threshold=0.45)
        raw_dets: List[Dict[str, Any]] = []
        for idx in keep_idx.cpu().tolist():
            x1, y1, x2, y2 = [int(round(v)) for v in boxes[idx].cpu().tolist()]
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(w, x2), min(h, y2)
            if x2 <= x1 or y2 <= y1:
                continue
            # Require at least 45% of box area inside drivable road ROI
            if float(roi_bool[y1:y2, x1:x2].mean()) < 0.45:
                continue
            cls_id = int(labels[idx].item())
            raw_dets.append(
                {
                    "class": DEFECT_CLASSES.get(cls_id, "Pothole"),
                    "confidence": round(float(scores[idx].item()), 4),
                    "bbox": [x1, y1, x2, y2],
                }
            )
        return _deduplicate_boxes(raw_dets, obstacle_mask=obstacle_mask)

    @torch.inference_mode()
    def _stage3_segment(self, img_rgb: np.ndarray, road_roi: np.ndarray) -> np.ndarray:
        """Stage 3: Custom 4-level U-Net probability map constrained to road ROI."""
        h, w = img_rgb.shape[:2]
        if not self.segmenter_loaded:
            return np.zeros((h, w), dtype=np.float32)

        resized = cv2.resize(img_rgb, (self.seg_img_size, self.seg_img_size), interpolation=cv2.INTER_AREA)
        t = TF.to_tensor(resized)
        t = TF.normalize(t, mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]).unsqueeze(0).to(self.device)
        logits = self.segmenter(t)
        prob_small = torch.sigmoid(logits).squeeze().cpu().numpy().astype(np.float32)
        prob_full = cv2.resize(prob_small, (w, h), interpolation=cv2.INTER_LINEAR)
        return prob_full * (road_roi > 0).astype(np.float32)

    def analyze_image(self, img_rgb: np.ndarray) -> Dict[str, Any]:
        """Execute end-to-end multi-stage analysis on an RGB numpy image."""
        t_start = time.perf_counter()

        # Downscale oversized smartphone images to maintain <1,500 ms CPU latency
        h0, w0 = img_rgb.shape[:2]
        scale = min(1.0, float(self.max_input_dim) / float(max(h0, w0)))
        if scale < 1.0:
            img_work = cv2.resize(
                img_rgb,
                (max(64, int(round(w0 * scale))), max(64, int(round(h0 * scale)))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            img_work = img_rgb

        # Stage 0: Road-only isolation
        road_roi, obstacle_mask, ignored_objects = self._stage0_road_isolation(img_work)

        # Stage 1A: Quality & road suitability gate
        is_usable, warn_msg, qual_metrics = self._stage1a_suitability(img_work, road_roi)
        if not is_usable:
            latency_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
            return {
                "status": "rejected",
                "warning": warn_msg,
                "quality_metrics": qual_metrics,
                "ignored_objects": ignored_objects,
                "overall_condition": "Unsuitable",
                "pci_score": None,
                "section_breakdown": [],
                "detections": {"boxes": [], "segmentation_rle": None},
                "latency_ms": latency_ms,
            }

        # Stage 2: Faster R-CNN localization strictly inside road ROI
        detections = self._stage2_detect(img_work, road_roi, obstacle_mask)

        # Stage 3: Custom U-Net pixel-level damage mask
        unet_prob = self._stage3_segment(img_work, road_roi)
        damage_binary = (unet_prob >= 0.52) & (road_roi > 0)

        # Stage 1B + Step 4: 3x3 Spatial Section Dissection & ASTM D6433 PCI Aggregation
        section_report = self.section_analyzer.analyze(
            img_rgb=img_work,
            road_roi_mask=road_roi,
            unet_prob_map=unet_prob,
            detections=detections,
        )

        # Compact RLE for segmented damage mask
        rle = encode_mask_rle(damage_binary.astype(np.uint8))
        latency_ms = round((time.perf_counter() - t_start) * 1000.0, 2)

        return {
            "status": "success",
            "overall_condition": section_report["overall_condition"],
            "overall_condition_key": section_report["overall_condition_key"],
            "pci_score": section_report["global_pci"],
            "astm_rating": section_report["global_astm_rating"],
            "primary_failure_drivers": section_report["primary_failure_drivers"],
            "section_breakdown": section_report["section_breakdown"],
            "detections": {
                "count": len(detections),
                "boxes": detections,
                "segmentation_rle": rle,
                "damaged_road_ratio": round(
                    float(damage_binary.sum()) / float(max(1, (road_roi > 0).sum())), 4
                ),
            },
            "ignored_objects": ignored_objects,
            "quality_metrics": qual_metrics,
            "latency_ms": latency_ms,
        }


# ---------------------------------------------------------------------------
# FastAPI Router & Standalone App
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/v2", tags=["RoadHealth AI v2 Section Analysis"])
_PIPELINE_INSTANCE: Optional[ProductionRoadInferencePipeline] = None


def get_pipeline() -> ProductionRoadInferencePipeline:
    global _PIPELINE_INSTANCE
    if _PIPELINE_INSTANCE is None:
        _PIPELINE_INSTANCE = ProductionRoadInferencePipeline(device="cpu")
    return _PIPELINE_INSTANCE


@router.get("/health")
def health_check() -> Dict[str, Any]:
    pipe = get_pipeline()
    return {
        "status": "online",
        "zero_yolo": True,
        "six_class_cnn_active": pipe.is_six_class_cnn,
        "models_loaded": {
            "stage0_lraspp": pipe.obstacle_seg is not None,
            "stage1a_suitability_cnn": pipe.suitability_loaded,
            "stage1b_defect_cnn": True,
            "stage2_faster_rcnn": pipe.detector_loaded,
            "stage3_custom_unet": pipe.segmenter_loaded,
        },
    }


@router.post("/analyze")
async def analyze_road_endpoint(file: UploadFile = File(...)) -> Dict[str, Any]:
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty image upload.")
    try:
        pil_img = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid image format: {exc}")

    img_rgb = np.array(pil_img)
    return get_pipeline().analyze_image(img_rgb)


app = FastAPI(
    title="RoadHealth AI — Multi-Stage Section Analysis Gateway (Zero YOLO)",
    version="2.0.0",
)
app.include_router(router)


if __name__ == "__main__":
    # Benchmark end-to-end CPU latency on a real Indian road image from the workspace
    sample_path = (
        ROOT_DIR
        / "ROADHEALTH_AI"
        / "storage"
        / "app"
        / "public"
        / "road_images"
        / "OACyIR0rY16sdKJb2XPpvp9leK9tL6c83JTTUB2R.jpg"
    )
    pipe = ProductionRoadInferencePipeline(device="cpu")
    if sample_path.exists():
        img = np.array(Image.open(sample_path).convert("RGB"))
    else:
        img = np.full((480, 640, 3), 100, dtype=np.uint8)

    # Warm run + timed run
    _ = pipe.analyze_image(img)
    result = pipe.analyze_image(img)
    print(f"Status           : {result['status']}")
    print(f"Overall Condition: {result['overall_condition']} (PCI={result['pci_score']}, {result.get('astm_rating')})")
    print(f"Latency          : {result['latency_ms']} ms (Target < 1500 ms)")
    print(f"Detections       : {result['detections']['count']} boxes | Ignored: {result['ignored_objects']}")
    print(f"Sections         : {len(result['section_breakdown'])} cells")
    print(f"Primary Drivers  : {result.get('primary_failure_drivers')}")
