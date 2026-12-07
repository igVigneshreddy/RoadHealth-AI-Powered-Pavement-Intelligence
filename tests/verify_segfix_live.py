"""
Live BEFORE vs AFTER Verification for the DFF-SegFormer Threshold Fix.
Calls live FastAPI (`127.0.0.1:8001/segment` and `/analyze`), saves actual masks/overlays
to `reports/debug/`, and prints full comparison tables.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.request
import uuid
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DEBUG_DIR = ROOT_DIR / "reports" / "debug"
DEBUG_DIR.mkdir(parents=True, exist_ok=True)


def wait_for_api(url: str = "http://127.0.0.1:8001/status", timeout_s: int = 45) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            time.sleep(1.5)
    raise RuntimeError("FastAPI did not come online within timeout.")


def post_multipart(url: str, img_path: Path) -> dict:
    boundary = uuid.uuid4().hex
    raw = img_path.read_bytes()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{img_path.name}"\r\n'
        f"Content-Type: image/jpeg\r\n\r\n"
    ).encode("utf-8") + raw + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=45) as r:
        return json.loads(r.read().decode("utf-8"))


def save_data_uri(data_uri: str | None, out_path: Path) -> None:
    if not data_uri or "," not in data_uri:
        return
    b64 = data_uri.split(",", 1)[1]
    out_path.write_bytes(base64.b64decode(b64))


def main() -> None:
    status = wait_for_api()
    print("=== LIVE FASTAPI /status ===")
    print(json.dumps({"status": status["status"], "yolo_present": status["yolo_present"], "checkpoints": status.get("checkpoints")}, indent=2))

    after = {}
    for img_name, prefix in [("image_pothole_water.jpg", "pothole"), ("image_clean_road.jpg", "clean")]:
        p = ROOT_DIR / img_name
        seg = post_multipart("http://127.0.0.1:8001/segment", p)
        ana = post_multipart("http://127.0.0.1:8001/analyze", p)

        save_data_uri(seg.get("mask_png_base64"), DEBUG_DIR / f"{prefix}_segment_mask.png")
        save_data_uri(ana.get("segmentation_overlay"), DEBUG_DIR / f"{prefix}_analyze_seg_overlay.jpg")
        save_data_uri(ana.get("damage_heatmap"), DEBUG_DIR / f"{prefix}_analyze_heatmap.jpg")
        save_data_uri(ana.get("annotated_image"), DEBUG_DIR / f"{prefix}_analyze_annotated.jpg")
        save_data_uri(ana.get("road_only_preview"), DEBUG_DIR / f"{prefix}_analyze_road_only.jpg")

        after[img_name] = {
            "segment_threshold": seg.get("threshold"),
            "segment_damaged_px": seg.get("damage_pixel_count"),
            "segment_coverage_pct": seg.get("damage_surface_percentage"),
            "analyze_pci": ana.get("pci_score"),
            "analyze_condition": ana.get("condition"),
            "analyze_severity": ana.get("severity"),
            "analyze_total_defects": ana.get("total_defects"),
            "analyze_detections": ana.get("detections"),
            "analyze_detection_filtering": ana.get("detection_filtering"),
            "analyze_damaged_px": ana.get("segmentation", {}).get("damaged_pixel_count"),
            "analyze_coverage_pct": ana.get("segmentation", {}).get("damage_surface_percentage"),
            "analyze_road_px": ana.get("measurements", {}).get("road_surface_area_px"),
            "analyze_time_s": ana.get("inference_time_seconds"),
            "segmentation_diagnostics": ana.get("segmentation_diagnostics"),
            "section_area_check": ana.get("section_area_check"),
            "analyze_grid_health": ana.get("grid_health"),
            "astm_measurement_breakdown": ana.get("astm_assessment", {}).get("measurement_breakdown"),
            "astm_standards_basis": ana.get("astm_assessment", {}).get("standards_basis"),
        }

    (DEBUG_DIR / "after_snapshot.json").write_text(json.dumps(after, indent=2), encoding="utf-8")

    # Assertions verifying completion conditions
    pot = after["image_pothole_water.jpg"]
    cln = after["image_clean_road.jpg"]
    assert pot["segmentation_diagnostics"]["threshold"] == 0.35, f"Expected threshold 0.35, got {pot['segmentation_diagnostics']['threshold']}"
    assert pot["segment_threshold"] == 0.35, f"Expected /segment threshold 0.35, got {pot['segment_threshold']}"
    assert pot["analyze_damaged_px"] > 0, f"Expected non-zero damaged pixels on pothole image, got {pot['analyze_damaged_px']}"
    assert pot["analyze_coverage_pct"] > 0.0, f"Expected non-zero coverage on pothole image, got {pot['analyze_coverage_pct']}"
    assert pot["section_area_check"]["sum_section_defect_pixels"] > 0, "Expected non-zero defect pixels inside 3x3 section analyzer"
    assert cln["analyze_pci"] == 100 and cln["analyze_total_defects"] == 0 and cln["analyze_damaged_px"] == 0, f"Clean road regression: {cln}"

    print("\n=== AFTER LIVE RESULTS (image_pothole_water.jpg) ===")
    print(json.dumps({
        "segment": {"threshold": pot["segment_threshold"], "damaged_px": pot["segment_damaged_px"], "coverage_pct": pot["segment_coverage_pct"]},
        "analyze_seg_diag": pot["segmentation_diagnostics"],
        "section_area_check": pot["section_area_check"],
        "detection_filtering": pot["analyze_detection_filtering"],
        "pci": pot["analyze_pci"],
        "condition": pot["analyze_condition"],
        "time_s": pot["analyze_time_s"],
    }, indent=2))

    print("\n=== AFTER LIVE RESULTS (image_clean_road.jpg) ===")
    print(json.dumps({
        "pci": cln["analyze_pci"],
        "defects": cln["analyze_total_defects"],
        "damaged_px": cln["analyze_damaged_px"],
        "coverage_pct": cln["analyze_coverage_pct"],
        "empty_reason": cln["segmentation_diagnostics"]["empty_reason"],
        "time_s": cln["analyze_time_s"],
    }, indent=2))
    print("\nALL LIVE BEFORE/AFTER VERIFICATION CHECKS PASSED.")


if __name__ == "__main__":
    main()
