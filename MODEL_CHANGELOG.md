# RoadHealth AI — Model Changelog

All original production checkpoints were backed up to `checkpoints/backups/` before any replacement.

## 1. Stage 0 — Road Isolation
- **Original Model**: `LRASPP-MobileNetV3-Large` (Torchvision VOC 21-class pretrained weights) + HSV heuristics.
- **New Model**: `DedicatedRoadSegmenter` wrapping `nvidia/segformer-b0-finetuned-cityscapes-512-1024` (`models/road_segmentation/road_segmenter.py`).
- **Reason for Replacement**: VOC weights lack a `road` semantic class; Cityscapes SegFormer-B0 (3.7M params) explicitly segments Class 0 (`road`) and 8 vehicle/person obstacle classes.
- **Measured Performance**: `road_pct=35.1%` (clean road) / `57.5%` (pothole road with `person, rider, car, motorcycle` excluded), ~135–215 ms CPU.
- **Rollback**: Set env var `ROADHEALTH_DISABLE_CITYSCAPES_STAGE0=1` to fall back to the original LRASPP + HSV road mask.

## 2. Stage 1C — 6-Class Road Defect Classification
- **Original Model**: `RoadHealthMobileNetV3` (`models/classification/best_defect_cnn_6class.pth`, img=112, trained on 14,736 images).
- **Candidate Models Trained**:
  - `checkpoints/classification/mobilenetv3_warmstart_improved.pth` (img=144, Joint 0.72 FocalCE + 0.28 Multi-Label BCE, 2,400 train imgs, 4 epochs, CPU=16.11 ms, Acc=56.17%, Macro-F1=53.93%, Multi-Label Macro-F1=58.41%).
  - `checkpoints/classification/dinov2_vits14_head.pth` (Meta DINOv2 ViT-S/14 + MLP head, img=224, 1,500 train imgs, 25 head epochs, CPU=168.07 ms, Acc=51.67%, Macro-F1=49.65%, Pothole F1=62.71%).
- **Production Decision**: Retained original `models/classification/best_defect_cnn_6class.pth` (`59.83%` Acc, `57.25%` Macro-F1 on 600 leak-free test images) because CPU-subset fine-tuning did not exceed the full-dataset baseline on single-label Macro-F1; configurable via `ROADHEALTH_CLASSIFIER_CKPT` for GPU-trained replacements (`training/colab_kaggle_full_train.py`).

## 3. Stage 2 — Object Detection
- **Original Model**: `Faster R-CNN MobileNetV3-Large FPN` (`checkpoints/backups/best_detector.pth`, min_size=360, max_size=576).
- **New Model**: Improved `Faster R-CNN MobileNetV3-Large FPN` (`checkpoints/detection/faster_rcnn_improved.pth`, min_size=480, max_size=768, Torchvision-reference warmup + cosine LR, balanced 4-class + clean-road sampling).
- **Reason for Replacement**: Recall jumped **4.27×** (`5.39% → 23.03%`), F1 jumped **2.23×** (`0.0920 → 0.2054`), and mAP@0.5 jumped **2.54×** (`0.0433 → 0.1101`) on the 200-image leak-free test split at virtually identical CPU latency (`368.5 ms` vs `357.0 ms`).
- **Training Dataset & Config**: `datasets/prepared/detection_splits.json` (balanced 270 train / 60 val / 200 test), 3 epochs, AdamW lr=6e-4, warmup+cosine, grad clip=5.0, seed=42.
- **Checkpoint Location**: `checkpoints/detection/faster_rcnn_improved.pth` (also configurable via `ROADHEALTH_DETECTOR_CKPT`).
- **Rollback**: Set `ROADHEALTH_DETECTOR_CKPT=checkpoints/backups/best_detector.pth` or copy `checkpoints/backups/best_detector.pth` over `models/detection/best_detector.pth`.

## 4. Stage 3 — Pixel-Level Segmentation
- **Original Model**: Custom 4-level `UNet` (`checkpoints/backups/best_segmenter.pth`, img=192).
- **New Model**: `DFF-SegFormer` (`checkpoints/segmentation/dff_segformer_best.pth`, adapted from `Wang-sora/DFF-SegFormer`, MiT-B0 + Semantic FPN + High-Res Detail Branch + FFM-Lite).
- **Reason for Replacement**: IoU increased **1.81×** (`0.0610 → 0.1104`), Dice increased **1.69×** (`0.1057 → 0.1787`), Precision increased **2.64×** (`0.0816 → 0.2157`), and CPU inference is **19% faster** (`173.6 ms` vs `214.4 ms`).
- **Training Dataset & Config**: `datasets/prepared/segmentation_splits.json` (refined box-constrained pseudo-masks, 200 train / 60 val / 200 test), 4 epochs, FocalBCEDiceLoss, AdamW lr=5e-4, CosineAnnealingLR, seed=42.
- **Checkpoint Location**: `checkpoints/segmentation/dff_segformer_best.pth` (configurable via `ROADHEALTH_SEGMENTER_CKPT` and `ROADHEALTH_SEGMENTER_ARCH`).
- **Rollback**: Set `ROADHEALTH_SEGMENTER_ARCH=unet` and `ROADHEALTH_SEGMENTER_CKPT=checkpoints/backups/best_segmenter.pth`.
