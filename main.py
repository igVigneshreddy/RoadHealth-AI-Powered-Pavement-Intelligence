"""
RoadHealth AI — Non-YOLO Multi-Class Road Health & Defect Analysis CLI Runner (`main.py`).

Supports:
  - Single-image inference & annotated overlay output
  - Single-pass dashcam video (.mp4/.avi/.mov) inference (strictly 1 pass per sampled frame, no loops)
  - Directory batch image inference
  - Optional training mode on multi-class datasets or `datasets/prepared/segmentation_splits.json`
  - Dynamic telemetry HUD + color-coded legend + structured JSON summary export
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import torch
import torch.nn as nn

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.data.dataset import CLASS_NAMES, IMAGENET_MEAN, IMAGENET_STD, RoadDefectDataset, create_road_dataloaders
from src.models import build_road_segmentation_model
from src.pipeline.severity import analyze_mask_severity, render_telemetry_overlay
from src.pipeline.trainer import train_segmentation_model

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv", ".webm"}


def preprocess_bgr_frame(bgr: np.ndarray, img_size: int = 256, apply_clahe: bool = True) -> torch.Tensor:
    """Resize, optionally apply LAB-CLAHE for outdoor illumination, and normalize to (1, 3, H, W)."""
    resized = cv2.resize(bgr, (img_size, img_size), interpolation=cv2.INTER_LINEAR)
    if apply_clahe:
        lab = cv2.cvtColor(resized, cv2.COLOR_BGR2LAB)
        l_ch, a_ch, b_ch = cv2.split(lab)
        l_ch = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(l_ch)
        resized = cv2.cvtColor(cv2.merge((l_ch, a_ch, b_ch)), cv2.COLOR_LAB2BGR)
    rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    mean = np.array(IMAGENET_MEAN, dtype=np.float32).reshape(1, 1, 3)
    std = np.array(IMAGENET_STD, dtype=np.float32).reshape(1, 1, 3)
    normed = (rgb - mean) / std
    return torch.from_numpy(normed.transpose(2, 0, 1)).unsqueeze(0).float()


@torch.inference_mode()
def analyze_single_frame(
    model: nn.Module,
    bgr_frame: np.ndarray,
    device: torch.device,
    img_size: int = 256,
    pixels_per_cm: float = 10.0,
    frame_idx: Optional[int] = None,
    apply_clahe: bool = True,
) -> Tuple[np.ndarray, np.ndarray, Dict[str, Any]]:
    """
    Analyze a single BGR frame ONCE (single forward pass + OpenCV severity extraction).
    Returns (class_mask_fullres, annotated_bgr, report_dict).
    """
    model.eval()
    t0 = time.perf_counter()
    h, w = bgr_frame.shape[:2]
    tensor = preprocess_bgr_frame(bgr_frame, img_size=img_size, apply_clahe=apply_clahe).to(device)
    logits = model(tensor)
    pred_small = torch.argmax(logits, dim=1).squeeze(0).cpu().numpy().astype(np.uint8)
    class_mask = cv2.resize(pred_small, (w, h), interpolation=cv2.INTER_NEAREST)

    severity = analyze_mask_severity(class_mask, pixels_per_cm=pixels_per_cm)
    annotated = render_telemetry_overlay(bgr_frame, class_mask, severity, frame_idx=frame_idx)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    severity["inference_ms"] = elapsed_ms
    if frame_idx is not None:
        severity["frame_index"] = int(frame_idx)
    return class_mask, annotated, severity


def run_image_inference(
    model: nn.Module,
    image_path: Path,
    output_dir: Path,
    device: torch.device,
    img_size: int = 256,
    pixels_per_cm: float = 10.0,
    checkpoint_loaded: bool = False,
    arch: str = "unet",
) -> Dict[str, Any]:
    """Run single-pass analysis on one image and save overlay + JSON summary."""
    bgr = cv2.imread(str(image_path))
    if bgr is None:
        raise FileNotFoundError(f"Could not read image: {image_path}")

    _, annotated, severity = analyze_single_frame(
        model=model,
        bgr_frame=bgr,
        device=device,
        img_size=img_size,
        pixels_per_cm=pixels_per_cm,
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    out_img_path = output_dir / f"{image_path.stem}_analyzed.png"
    cv2.imwrite(str(out_img_path), annotated)

    summary = {
        "mode": "image",
        "input_path": str(image_path),
        "output_image": str(out_img_path),
        "arch": arch,
        "yolo_present": False,
        "checkpoint_loaded": checkpoint_loaded,
        "class_names": CLASS_NAMES,
        "analysis": severity,
    }
    json_path = output_dir / f"{image_path.stem}_summary.json"
    json_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    summary["summary_json"] = str(json_path)
    return summary


def run_video_inference_single_pass(
    model: nn.Module,
    video_path: Path,
    output_dir: Path,
    device: torch.device,
    img_size: int = 256,
    pixels_per_cm: float = 10.0,
    frame_stride: int = 10,
    max_frames: int = 60,
    checkpoint_loaded: bool = False,
    arch: str = "unet",
) -> Dict[str, Any]:
    """
    Process a dashcam video in a strict SINGLE PASS:
      - Reads forward sequentially without seeking back or re-inspecting frames.
      - Inspects each sampled frame index strictly ONE time (guarded by `visited_frames`).
      - Bounded by `max_frames` and EOF so it can never enter an infinite loop.
    """
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"Unable to open video file: {video_path}")

    output_dir.mkdir(parents=True, exist_ok=True)
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 640)
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 360)
    total_video_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)

    out_video_path = output_dir / f"{video_path.stem}_analyzed.mp4"
    out_fps = max(1.0, fps / max(1, frame_stride))
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(out_video_path), fourcc, out_fps, (width, height))

    frame_reports: List[Dict[str, Any]] = []
    visited_frames: set[int] = set()
    stride = max(1, int(frame_stride))
    cap_limit = max(1, int(max_frames))

    raw_idx = 0
    try:
        while len(frame_reports) < cap_limit:
            ret, frame = cap.read()
            if not ret or frame is None:
                break
            if raw_idx % stride == 0 and raw_idx not in visited_frames:
                visited_frames.add(raw_idx)
                _, annotated, sev = analyze_single_frame(
                    model=model,
                    bgr_frame=frame,
                    device=device,
                    img_size=img_size,
                    pixels_per_cm=pixels_per_cm,
                    frame_idx=raw_idx,
                )
                writer.write(annotated)
                frame_reports.append(sev)
            raw_idx += 1
            if total_video_frames > 0 and raw_idx >= total_video_frames:
                break
    finally:
        cap.release()
        writer.release()

    if frame_reports:
        avg_crack_cm = round(float(np.mean([r["cracks"]["crack_length_cm"] for r in frame_reports])), 2)
        max_potholes = int(max(r["potholes"]["pothole_count"] for r in frame_reports))
        total_pothole_detections = int(sum(r["potholes"]["pothole_count"] for r in frame_reports))
        mean_deduct = round(float(np.mean([r["pavement_distress_index"]["deduct_value_clamped"] for r in frame_reports])), 2)
        mean_pci = round(float(np.mean([r["pavement_distress_index"]["pci_estimate"] for r in frame_reports])), 2)
        overall_cond = "Good" if mean_pci >= 70.0 else ("Fair" if mean_pci >= 45.0 else "Poor")
    else:
        avg_crack_cm = 0.0
        max_potholes = 0
        total_pothole_detections = 0
        mean_deduct = 0.0
        mean_pci = 100.0
        overall_cond = "Good"

    summary = {
        "mode": "video_single_pass",
        "input_path": str(video_path),
        "output_video": str(out_video_path),
        "arch": arch,
        "yolo_present": False,
        "checkpoint_loaded": checkpoint_loaded,
        "total_video_frames": total_video_frames,
        "frames_analyzed_once": len(frame_reports),
        "frame_stride": stride,
        "aggregate": {
            "mean_crack_length_cm": avg_crack_cm,
            "max_potholes_in_frame": max_potholes,
            "cumulative_pothole_observations": total_pothole_detections,
            "mean_deduct_value": mean_deduct,
            "mean_pci_estimate": mean_pci,
            "overall_road_condition": overall_cond,
        },
        "frames": frame_reports,
    }
    json_path = output_dir / f"{video_path.stem}_summary.json"
    json_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    summary["summary_json"] = str(json_path)
    return summary


def load_model_for_runner(
    arch: str,
    checkpoint: Optional[Path],
    device: torch.device,
    bilinear: bool = False,
    dropout: float = 0.0,
) -> Tuple[nn.Module, bool]:
    """Build the requested non-YOLO model and optionally load checkpoint weights."""
    model = build_road_segmentation_model(
        arch=arch,
        num_classes=4,
        bilinear=bilinear,
        dropout_rate=dropout,
        pretrained=False,
    ).to(device)
    loaded = False
    if checkpoint is not None and checkpoint.exists():
        ckpt = torch.load(str(checkpoint), map_location=device, weights_only=False)
        state = ckpt["model_state_dict"] if isinstance(ckpt, dict) and "model_state_dict" in ckpt else ckpt
        model.load_state_dict(state)
        loaded = True
    model.eval()
    return model, loaded


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Non-YOLO Road Health & Defect Analysis System")
    parser.add_argument("--input", type=str, default=None, help="Path to road image, video (.mp4), or image folder")
    parser.add_argument("--arch", type=str, default="unet", choices=["unet", "resnet34_unet", "deeplabv3plus"])
    parser.add_argument("--bilinear", action="store_true", help="Use bilinear upsampling in U-Net instead of ConvTranspose2d")
    parser.add_argument("--dropout", type=float, default=0.0, help="Dropout2d probability in U-Net/DeepLabV3+")
    parser.add_argument("--checkpoint", type=str, default=None, help="Optional trained .pth checkpoint path")
    parser.add_argument("--output-dir", type=str, default="outputs/road_analysis_cli", help="Directory for overlays and JSON")
    parser.add_argument("--img-size", type=int, default=256, help="Network input resolution")
    parser.add_argument("--pixels-per-cm", type=float, default=10.0, help="Calibration scale (pixels per cm)")
    parser.add_argument("--frame-stride", type=int, default=10, help="Video sampling stride (inspect every Nth frame once)")
    parser.add_argument("--max-frames", type=int, default=60, help="Hard cap on sampled video frames")
    parser.add_argument("--device", type=str, default="cuda" if torch.cuda.is_available() else "cpu")
    parser.add_argument("--train-splits", type=str, default=None, help="Optional splits JSON to train model before saving")
    parser.add_argument("--epochs", type=int, default=2, help="Epochs if --train-splits is provided")
    parser.add_argument("--max-train-samples", type=int, default=64, help="Subset limit when training from splits JSON")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    device = torch.device(args.device)
    output_dir = Path(args.output_dir)
    ckpt_path = Path(args.checkpoint) if args.checkpoint else None

    if args.train_splits:
        splits_path = Path(args.train_splits)
        train_ds = RoadDefectDataset.from_splits_json(
            splits_path, split="train", img_size=args.img_size, max_samples=args.max_train_samples
        )
        val_ds = RoadDefectDataset.from_splits_json(
            splits_path, split="val", img_size=args.img_size, max_samples=max(8, args.max_train_samples // 4)
        )
        train_loader, val_loader = create_road_dataloaders(train_ds, val_ds, batch_size=4)
        model = build_road_segmentation_model(
            arch=args.arch, num_classes=4, bilinear=args.bilinear, dropout_rate=args.dropout
        )
        output_dir.mkdir(parents=True, exist_ok=True)
        save_ckpt = ckpt_path or (output_dir / f"{args.arch}_multiclass.pth")
        res = train_segmentation_model(
            model=model,
            train_loader=train_loader,
            val_loader=val_loader,
            epochs=args.epochs,
            device=device,
            checkpoint_path=str(save_ckpt),
        )
        print(json.dumps({"trained": True, "checkpoint": str(save_ckpt), **res}, indent=2))
        if args.input is None:
            return 0
        ckpt_path = save_ckpt

    if args.input is None:
        print("Provide --input <image_or_video_path> or --train-splits <json_path>. Use --help for options.")
        return 1

    in_path = Path(args.input)
    model, loaded = load_model_for_runner(
        arch=args.arch, checkpoint=ckpt_path, device=device, bilinear=args.bilinear, dropout=args.dropout
    )

    if in_path.is_dir():
        results = []
        for img_p in sorted(in_path.iterdir()):
            if img_p.suffix.lower() in IMAGE_EXTS:
                results.append(
                    run_image_inference(
                        model, img_p, output_dir, device, args.img_size, args.pixels_per_cm, loaded, args.arch
                    )
                )
        batch_json = output_dir / "batch_summary.json"
        batch_json.write_text(json.dumps({"count": len(results), "results": results}, indent=2), encoding="utf-8")
        print(f"Processed {len(results)} images. Summary: {batch_json}")
        return 0

    ext = in_path.suffix.lower()
    if ext in VIDEO_EXTS:
        summary = run_video_inference_single_pass(
            model=model,
            video_path=in_path,
            output_dir=output_dir,
            device=device,
            img_size=args.img_size,
            pixels_per_cm=args.pixels_per_cm,
            frame_stride=args.frame_stride,
            max_frames=args.max_frames,
            checkpoint_loaded=loaded,
            arch=args.arch,
        )
        print(
            f"[Video Single-Pass] Frames={summary['frames_analyzed_once']} | "
            f"Cond={summary['aggregate']['overall_road_condition']} | "
            f"Summary={summary['summary_json']}"
        )
        return 0

    summary = run_image_inference(
        model=model,
        image_path=in_path,
        output_dir=output_dir,
        device=device,
        img_size=args.img_size,
        pixels_per_cm=args.pixels_per_cm,
        checkpoint_loaded=loaded,
        arch=args.arch,
    )
    pdi = summary["analysis"]["pavement_distress_index"]
    cracks = summary["analysis"]["cracks"]
    potholes = summary["analysis"]["potholes"]
    print(
        f"[Image] Cond={pdi['road_condition']} (Deduct={pdi['deduct_value']}) | "
        f"CrackLen={cracks['crack_length_cm']} cm | Potholes={potholes['pothole_count']} | "
        f"Summary={summary['summary_json']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
