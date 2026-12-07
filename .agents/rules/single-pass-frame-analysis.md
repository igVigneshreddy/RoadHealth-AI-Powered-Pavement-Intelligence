---
description: Enforce single-pass frame inspection and prevent video/screenshot loops.
---

# Single-Pass Frame & Video Analysis Rule

1. **No Screenshot or Browser Loops on Videos**: When asked to learn from YouTube tutorials or video resources, retrieve transcripts, documentation, or summaries first via search/API tools. Never enter a loop taking repeated screenshots of video frames.
2. **One Inspection Pass per Frame**: Whether analyzing reference media or building/running RoadHealth AI video inference (`main.py`, `ROADHEALTH_AI/python-api/main.py`), inspect each sampled frame **strictly once**:
   - Track visited frame indices in a `set` (`visited_frames`) so no frame is decoded or inferred twice.
   - Always bound video loops with explicit `frame_stride`, `max_frames`, and EOF/`total_video_frames` guards.
3. **Zero YOLO Policy**: Keep all road segmentation, detection, and severity pipelines strictly YOLO-free (PyTorch U-Net / ResNet34-UNet / DeepLabV3+ / DFF-SegFormer / Faster R-CNN + OpenCV geometry).
