#!/usr/bin/env bash
# Loops each sample clip into MediaMTX as rtsp://localhost:8554/<cam>
set -euo pipefail
cd "$(dirname "$0")/footage"
mkdir -p ../../var/log
for f in cam*.mp4; do
  cam="${f%%_*}"
  nohup ffmpeg -hide_banner -loglevel error -re -stream_loop -1 -i "$f" \
    -c:v libx264 -preset ultrafast -tune zerolatency -g 24 -an \
    -f rtsp -rtsp_transport tcp "rtsp://localhost:8554/$cam" \
    > "../../var/log/$cam.ffmpeg.log" 2>&1 &
  echo "$cam -> rtsp://localhost:8554/$cam (pid $!)"
done
