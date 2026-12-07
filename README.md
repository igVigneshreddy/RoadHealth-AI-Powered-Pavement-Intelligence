# RoadHealth AI — Non-YOLO Pavement Intelligence & LiDAR 3D Inspection

End-to-end **Zero-YOLO** road health inspection, multi-class semantic segmentation, 3D LiDAR depth & road-plane analysis, geometric crack/pothole severity extraction, and ASTM D6433 Pavement Condition Index (PCI) platform.

> **Live GitHub Pages Demo Portal**: Once GitHub Pages is enabled on `main` / `/docs` (or via the included GitHub Actions workflow), access `https://igvigneshreddy.github.io/RoadHealth-AI-Powered-Pavement-Intelligence/`.  
> *Note*: GitHub Pages hosts the static frontend and camera/API connector; full PyTorch + Laravel inference runs on a Python/PHP compute host (locally or via cloud container).

---

## Key Capabilities

1. **Zero-YOLO Deep Segmentation (`src/models/`)**:
   - **U-Net & ResNet34-UNet** ([`src/models/unet.py`](src/models/unet.py)) with arbitrary channel depths, dropout, He initialization, and `ConvTranspose2d` / bilinear upsampling toggle.
   - **DeepLabV3+ with ASPP** ([`src/models/deeplab.py`](src/models/deeplab.py)) using multi-rate dilated convolutions and stride-4 low-level feature skip fusion for thin cracks vs. broad potholes.
   - **Composite Focal + Soft Dice Loss** ([`src/metrics/losses.py`](src/metrics/losses.py)) with bounded log-inverse class weighting ($w_c = 1 / \ln(1.02 + p_c)$) for severe foreground imbalance (`<2%` crack pixels).

2. **Dataset & Outdoor Augmentations (`src/data/dataset.py`)**:
   - `RoadDefectDataset` supporting multi-class masks and `datasets/prepared/segmentation_splits.json`.
   - Albumentations pipeline resilient to outdoor lighting: `CLAHE`, `RandomBrightnessContrast`, `MotionBlur`, `Perspective`, and `HorizontalFlip`.

3. **Quantitative Severity & Geometric Extraction (`src/pipeline/severity.py`)**:
   - **Cracks (Class 1)**: Morphological thinning / skeletonization + Euclidean distance transform for cumulative length (`px`, `cm`, `m`) and mean crack aperture (`mm`).
   - **Alligator Cracking (Class 2)**: Patch count and surface area.
   - **Potholes (Class 3)**: Contour extraction, bounding geometry, convex hull deficit, and equivalent diameter ($\sqrt{4A / \pi}$).
   - **Pavement Distress Index**: $\text{Deduct Value} = \alpha \cdot \text{Crack Length} + \beta \cdot \text{Alligator Area} + \gamma \cdot \text{Pothole Area}$.

4. **Road-vs-Non-Road & Anti-Photobombing Gate (`src/pipeline/road_gate.py`)**:
   - Rejects random non-road photos, covered lenses, selfies, and foreground photobombing (`person`/`rider` + YCrCb skin-occlusion guard).
   - **Live Camera Road-Only Mode**: Masks out all non-road pixels (`road_only_view=true`) so only the isolated pavement surface, 3D depth depressions, cracks, and potholes are visible and analyzed.

5. **Full Web Platform (`ROADHEALTH_AI/`) & Single-Pass CLI (`main.py`)**:
   - Laravel 12 web dashboard (`http://127.0.0.1:8000`) + FastAPI Vision & LiDAR 3D Gateway (`http://127.0.0.1:8001`).
   - Single-pass image and `.mp4` dashcam CLI (`main.py`) with telemetry HUD and JSON export.

---

## Quick Start (Local)

### 1. Run Unit & Pipeline Tests
```bash
pytest tests/test_pipeline.py -v
python tests/test_pci_and_models.py
```

### 2. Run Standalone CLI (Single-Pass Image or Video)
```bash
python main.py --input image_pothole_water.jpg --arch deeplabv3plus --output-dir outputs/cli
python main.py --input dashcam.mp4 --arch unet --bilinear --frame-stride 10 --max-frames 60
```

### 3. Run the Full Web + Live LiDAR 3D Camera App
```bash
# Terminal 1: Python AI & LiDAR 3D Gateway (Port 8001)
cd ROADHEALTH_AI/python-api
uvicorn main:app --host 127.0.0.1 --port 8001

# Terminal 2: Laravel Web App (Port 8000)
cd ROADHEALTH_AI
php -d max_execution_time=300 -S 127.0.0.1:8000 -t public
```
