"""Re-export shim for `ROADHEALTH_AI/python-api/road_lidar_plane.py`."""

from __future__ import annotations

import sys
from pathlib import Path

_API_DIR = Path(__file__).resolve().parent.parent / "ROADHEALTH_AI" / "python-api"
if str(_API_DIR) not in sys.path:
    sys.path.insert(0, str(_API_DIR))

from road_lidar_plane import HybridRoadLiDARPlane  # noqa: E402,F401
