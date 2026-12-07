"""Quantitative severity extraction, training utilities, and overlay rendering."""

from src.pipeline.severity import (
    CLASS_COLORS_BGR,
    analyze_alligator,
    analyze_cracks,
    analyze_mask_severity,
    analyze_potholes,
    compute_pavement_distress_index,
    render_telemetry_overlay,
    skeletonize_mask,
)
from src.pipeline.trainer import evaluate_epoch, train_segmentation_model, train_step

__all__ = [
    "CLASS_COLORS_BGR",
    "analyze_alligator",
    "analyze_cracks",
    "analyze_mask_severity",
    "analyze_potholes",
    "compute_pavement_distress_index",
    "evaluate_epoch",
    "render_telemetry_overlay",
    "skeletonize_mask",
    "train_segmentation_model",
    "train_step",
]
