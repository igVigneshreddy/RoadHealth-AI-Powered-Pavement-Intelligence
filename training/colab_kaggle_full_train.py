"""
RoadHealth AI — GPU-Ready Full-Scale Training Runner (Google Colab / Kaggle Compatible).

Runs the exact same leak-free dataset preparation and Phase 5 training scripts at full
dataset scale when a CUDA GPU is available (e.g., Google Colab T4 / Kaggle P100/T4x2):
  1. `training/prepare_datasets.py`
  2. `training/classification/train_classifiers.py --train-per-class 2500 --val-per-class 500 --test-max 2792 --epochs-mnet 20 --epochs-dino 40`
  3. `training/detection/train_faster_rcnn.py --train-per-class 1000 --clean-train 400 --val-max 500 --test-max 1701 --epochs 12 --batch-size 8`
  4. `training/segmentation/train_segmenters.py --train-max 5000 --val-max 1000 --test-max 1414 --epochs 20 --img-size 256`

Zero YOLO / Zero Ultralytics. Pure PyTorch + Torchvision.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


def run_step(cmd: list[str]) -> None:
    print(f"\n>>> Running: {' '.join(cmd)}")
    subprocess.run(cmd, cwd=str(ROOT_DIR), check=True)


def main() -> None:
    py = sys.executable
    run_step([py, "training/prepare_datasets.py"])
    run_step([
        py, "training/classification/train_classifiers.py",
        "--train-per-class", "2500", "--val-per-class", "500",
        "--test-max", "2792", "--epochs-mnet", "20", "--epochs-dino", "40",
    ])
    run_step([
        py, "training/detection/train_faster_rcnn.py",
        "--train-per-class", "1000", "--clean-train", "400",
        "--val-max", "500", "--test-max", "1701", "--epochs", "12", "--batch-size", "8",
    ])
    run_step([
        py, "training/segmentation/train_segmenters.py",
        "--train-max", "5000", "--val-max", "1000",
        "--test-max", "1414", "--epochs", "20", "--img-size", "256",
    ])


if __name__ == "__main__":
    main()
