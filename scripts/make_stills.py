"""Extract the first (empty-scene) frame of each simulated camera video into lab/stills/.

    python scripts/make_stills.py

Used by lab mode so no video decoding, ffmpeg or Frigate is needed. The source videos are the
Intel IoT DevKit sample videos (CC BY 4.0, see sim/footage/LICENSE-intel-sample-videos.txt).
"""
from pathlib import Path

import cv2

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {"cam1": "cam1_lobby", "cam2": "cam2_carpark", "cam3": "cam3_corridor", "cam4": "cam4_perimeter"}

out = ROOT / "lab" / "stills"
out.mkdir(parents=True, exist_ok=True)
for cam, name in SOURCES.items():
    cap = cv2.VideoCapture(str(ROOT / "sim" / "footage" / f"{name}.mp4"))
    ok, frame = cap.read()
    cap.release()
    if not ok:
        raise SystemExit(f"cannot read {name}.mp4")
    cv2.imwrite(str(out / f"{cam}.jpg"), frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
    print(f"{cam}.jpg  {frame.shape[1]}x{frame.shape[0]}")
