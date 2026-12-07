from __future__ import annotations

import base64
import json
import time
import urllib.request
import uuid
from pathlib import Path

DEBUG_DIR = Path(r"c:\Users\vigne\Desktop\capstone\reports\debug\downloads_check")
DEBUG_DIR.mkdir(parents=True, exist_ok=True)


def post_img(p: Path) -> dict:
    b = uuid.uuid4().hex
    body = (
        f"--{b}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{p.name}"\r\n'
        f"Content-Type: image/jpeg\r\n\r\n"
    ).encode() + p.read_bytes() + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(
        "http://127.0.0.1:8001/analyze",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={b}"},
    )
    with urllib.request.urlopen(req, timeout=45) as r:
        return json.loads(r.read().decode())


def save_uri(uri: str | None, out: Path) -> None:
    if uri and "," in uri:
        out.write_bytes(base64.b64decode(uri.split(",", 1)[1]))


def main() -> None:
    for _ in range(20):
        try:
            urllib.request.urlopen("http://127.0.0.1:8001/status", timeout=3)
            break
        except Exception:
            time.sleep(1.5)

    imgs = [
        Path(r"C:\Users\vigne\Downloads\r5.jpg"),
        Path(r"C:\Users\vigne\Downloads\r4.jpg"),
        Path(r"C:\Users\vigne\Downloads\r1.jpg"),
        Path(r"C:\Users\vigne\Downloads\r2.jpg"),
        Path(r"C:\Users\vigne\Downloads\broken_road_4.jpg"),
        Path(r"c:\Users\vigne\Desktop\capstone\image_clean_road.jpg"),
        Path(r"c:\Users\vigne\Desktop\capstone\image_pothole_water.jpg"),
    ]
    for p in imgs:
        r = post_img(p)
        stem = p.stem
        save_uri(r.get("annotated_image"), DEBUG_DIR / f"{stem}_annotated.jpg")
        save_uri(r.get("road_only_preview"), DEBUG_DIR / f"{stem}_road_only.jpg")
        save_uri(r.get("segmentation_overlay"), DEBUG_DIR / f"{stem}_seg_overlay.jpg")
        save_uri(r.get("damage_heatmap"), DEBUG_DIR / f"{stem}_heatmap.jpg")
        save_uri(r.get("lidar_overlay"), DEBUG_DIR / f"{stem}_lidar.jpg")
        print(
            f"{p.name:24s} | PCI={r['pci_score']:3d} ({r['condition']:9s} / {r['severity']:8s}) | "
            f"dets={r['total_defects']} | road={r['road_only_isolation']['road_surface_pct']}% | "
            f"cov={r['segmentation']['damage_surface_percentage']}% | "
            f"lidar3d={r['lidar_3d']['geometric_features'].get('total_3d_distress_pct')}% | "
            f"time={r['inference_time_seconds']}s"
        )


if __name__ == "__main__":
    main()
