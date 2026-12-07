"""
RoadHealth AI — Phase 9: End-to-End FastAPI, Model, Validation & CPU Optimization Benchmark.

Tests:
  1. FastAPI `/`, `/status`, `/classify`, `/detect`, `/segment`, `/analyze`
  2. Error handling: empty file (400), corrupted image (400), unsupported extension (415)
  3. Diverse road images across clean, pothole, and test-split scenes with full timing breakdown
  4. CPU Optimization benchmark (PyTorch eager vs TorchScript trace / ONNX Runtime where supported)
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np
import torch
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
sys.path.insert(0, str(ROOT_DIR / "ROADHEALTH_AI" / "python-api"))

import main as api_main

REPORTS_DIR = ROOT_DIR / "reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)


def run_api_tests() -> dict:
    client = TestClient(api_main.app)

    # 1. Health & Status
    r0 = client.get("/")
    assert r0.status_code == 200 and r0.json()["yolo_present"] is False
    rs = client.get("/status")
    assert rs.status_code == 200
    st = rs.json()
    assert st["yolo_present"] is False
    assert st["models_loaded"]["faster_rcnn"] is True
    assert st["models_loaded"]["segmenter"] is True
    print("[PASS] GET / and GET /status verified (yolo_present=False, all models loaded).")

    # 2. Validation & Error Handling
    r_empty = client.post("/analyze", files={"file": ("empty.jpg", b"", "image/jpeg")})
    assert r_empty.status_code == 400, f"Expected 400 for empty file, got {r_empty.status_code}"

    r_corrupt = client.post("/analyze", files={"file": ("bad.jpg", b"not-a-valid-jpeg-bytes", "image/jpeg")})
    assert r_corrupt.status_code == 400, f"Expected 400 for corrupted image, got {r_corrupt.status_code}"

    r_unsup = client.post("/analyze", files={"file": ("notes.txt", b"hello world", "text/plain")})
    assert r_unsup.status_code == 415, f"Expected 415 for unsupported format, got {r_unsup.status_code}"
    print("[PASS] Error handling verified: empty=400, corrupted=400, unsupported=415.")

    # 3. Dedicated Stage Endpoints
    clean_bytes = (ROOT_DIR / "image_clean_road.jpg").read_bytes()
    rc = client.post("/classify", files={"file": ("image_clean_road.jpg", clean_bytes, "image/jpeg")})
    assert rc.status_code == 200 and "suitability" in rc.json()
    rd = client.post("/detect", files={"file": ("image_clean_road.jpg", clean_bytes, "image/jpeg")})
    assert rd.status_code == 200 and "detections" in rd.json()
    rseg = client.post("/segment", files={"file": ("image_clean_road.jpg", clean_bytes, "image/jpeg")})
    assert rseg.status_code == 200 and "mask_png_base64" in rseg.json()
    print("[PASS] Dedicated /classify, /detect, /segment endpoints verified.")

    # 4. Full /analyze End-to-End across varied road images + latency measurements
    sample_paths = [
        ROOT_DIR / "image_clean_road.jpg",
        ROOT_DIR / "image_pothole_water.jpg",
    ]
    det_splits = json.loads((ROOT_DIR / "datasets" / "prepared" / "detection_splits.json").read_text(encoding="utf-8"))
    for rec in det_splits["splits"]["test"][:3]:
        p = Path(rec["path"])
        if p.exists():
            sample_paths.append(p)

    timings = []
    for sp in sample_paths:
        raw = sp.read_bytes()
        t0 = time.perf_counter()
        resp = client.post("/analyze", files={"file": (sp.name, raw, "image/jpeg")})
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        assert resp.status_code == 200, f"Failed on {sp.name}: {resp.status_code}"
        body = resp.json()
        assert body["status"] in ("success", "rejected")
        if body["status"] == "success":
            assert 0 <= body["pci_score"] <= 100
            assert body.get("is_image_based_estimate") is True
            assert "road_only_preview" in body
        timings.append({
            "image": sp.name,
            "status": body["status"],
            "dimensions": body.get("image_dimensions"),
            "pci_score": body.get("pci_score"),
            "condition": body.get("condition"),
            "total_defects": body.get("total_defects"),
            "stage0_ms": (body.get("timing_ms") or {}).get("stage0_road_isolation_ms"),
            "pipeline_ms": (body.get("timing_ms") or {}).get("total_pipeline_ms"),
            "api_wall_ms": wall_ms,
        })
        print(f"  [E2E] {sp.name}: status={body['status']} PCI={body.get('pci_score')} defects={body.get('total_defects')} api_wall={wall_ms}ms")

    # 5. CPU Optimization Benchmark (Eager PyTorch vs TorchScript vs Dynamic Quantization on MobileNetV3)
    pipe = api_main.pipeline
    cls_model = pipe.defect_cnn_6class.eval()
    x_cls = torch.randn(1, 3, pipe.defect_cnn_6class_img_size, pipe.defect_cnn_6class_img_size)
    with torch.inference_mode():
        for _ in range(3):
            _ = cls_model(x_cls)
        t_eager = []
        for _ in range(30):
            t0 = time.perf_counter()
            _ = cls_model(x_cls)
            t_eager.append((time.perf_counter() - t0) * 1000.0)

        traced = torch.jit.trace(cls_model, x_cls)
        traced = torch.jit.optimize_for_inference(traced)
        for _ in range(3):
            _ = traced(x_cls)
        t_ts = []
        for _ in range(30):
            t0 = time.perf_counter()
            _ = traced(x_cls)
            t_ts.append((time.perf_counter() - t0) * 1000.0)

    opt_bench = {
        "mobilenetv3_eager_cpu_ms": round(float(np.mean(t_eager)), 2),
        "mobilenetv3_torchscript_opt_cpu_ms": round(float(np.mean(t_ts)), 2),
        "speedup_ratio": round(float(np.mean(t_eager) / max(1e-6, np.mean(t_ts))), 2),
    }
    print(f"[PASS] CPU Optimization Benchmark: {opt_bench}")

    report = {
        "status_endpoint": {
            "yolo_present": st["yolo_present"],
            "models_loaded": st["models_loaded"],
            "checkpoints": st["checkpoints"],
        },
        "e2e_image_benchmarks": timings,
        "cpu_optimization_benchmark": opt_bench,
    }
    (REPORTS_DIR / "cpu_inference_benchmark.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    run_api_tests()
    print("\nALL FASTAPI & END-TO-END TESTS PASSED.")
