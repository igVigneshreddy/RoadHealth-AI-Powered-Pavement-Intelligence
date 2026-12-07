"""Live verification of the /lidar-live HUD page and /lidar-stream-frame FastAPI endpoint."""
import base64
import json
import os
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

ROOT = Path(r"c:\Users\vigne\Desktop\capstone")
OUT_DIR = ROOT / "reports" / "debug" / "lidar"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def wait_for_health(url: str, timeout: int = 90) -> dict:
    deadline = time.time() + timeout
    last_err = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            time.sleep(2)
    raise RuntimeError(f"Service at {url} did not become ready in {timeout}s: {last_err}")


def check_laravel_hud() -> None:
    url = "http://127.0.0.1:8000/lidar-live"
    with urllib.request.urlopen(url, timeout=10) as resp:
        html = resp.read().decode("utf-8")
        assert resp.status == 200, f"Expected 200, got {resp.status}"
        for token in [
            "hud-canvas",
            "corner-dock",
            "hud-minimap",
            "hud-heatmap-img",
            "toggleRecording",
            "lidar-stream-frame",
        ]:
            assert token in html, f"Missing expected HUD element/symbol '{token}' in /lidar-live HTML"
    print("[PASS] GET http://127.0.0.1:8000/lidar-live -> HTTP 200 with all HUD controls")


def post_multipart_frame(img_path: Path, heading_deg: float = 45.0, steer_bias: float = 0.0) -> dict:
    boundary = "----RoadHealthLiDARBoundary7MA4YWxkTrZu0gW"
    img_bytes = img_path.read_bytes()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{img_path.name}"\r\n'
        f"Content-Type: image/jpeg\r\n\r\n"
    ).encode("utf-8") + img_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    url = f"http://127.0.0.1:8001/lidar-stream-frame?heading_deg={heading_deg}&steer_bias={steer_bias}"
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert resp.status == 200, f"Expected 200, got {resp.status}"
    data = json.loads(raw)
    data["_roundtrip_ms"] = round(elapsed_ms, 1)
    return data


def save_data_url(data_url: str, out_path: Path) -> int:
    assert data_url and "," in data_url, f"Invalid data URL for {out_path.name}"
    raw = base64.b64decode(data_url.split(",", 1)[1])
    out_path.write_bytes(raw)
    return len(raw)


def main() -> int:
    health = wait_for_health("http://127.0.0.1:8001/", timeout=90)
    print(f"[PASS] FastAPI / ready: {json.dumps(health)}")

    check_laravel_hud()

    samples = [
        ("r5", Path(r"C:\Users\vigne\Downloads\r5.jpg"), 45.0, 0.12),
        ("pothole_water", ROOT / "image_pothole_water.jpg", 180.0, -0.08),
        ("r2_clean", Path(r"C:\Users\vigne\Downloads\r2.jpg"), 0.0, 0.0),
    ]

    for tag, path, heading, steer in samples:
        if not path.exists():
            print(f"[SKIP] Missing sample: {path}")
            continue
        res = post_multipart_frame(path, heading_deg=heading, steer_bias=steer)
        assert res.get("status") == "ok", f"Unexpected status for {tag}: {res}"
        pci = res["pci_score"]
        assert 0 <= pci <= 100, f"PCI out of bounds: {pci}"
        ov_bytes = save_data_url(res["overlay_frame"], OUT_DIR / f"stream_{tag}_overlay.jpg")
        hm_bytes = save_data_url(res["heatmap_mini"], OUT_DIR / f"stream_{tag}_heatmap.jpg")
        geo = res.get("geometric_features", {})
        print(
            f"[PASS] /lidar-stream-frame ({tag}): PCI={pci} ({res.get('condition')}) | "
            f"dep_pct={geo.get('depression_area_pct')}% | max_dep={geo.get('max_depression_depth')} | "
            f"server_ms={res.get('processing_ms')}ms | roundtrip_ms={res['_roundtrip_ms']}ms | "
            f"overlay={ov_bytes}B | heatmap={hm_bytes}B"
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
