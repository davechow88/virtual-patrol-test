#!/bin/sh
# Loop each sample clip into MediaMTX as rtsp://mediamtx:8554/<cam>. Restarts a stream if it dies.
cd /footage
for f in cam*.mp4; do
  cam="${f%%_*}"
  ( while true; do
      ffmpeg -hide_banner -loglevel error -re -stream_loop -1 -i "$f" \
        -c:v libx264 -preset ultrafast -tune zerolatency -g 24 -an \
        -f rtsp -rtsp_transport tcp "rtsp://mediamtx:8554/$cam"
      echo "$cam stream stopped; restarting in 2s"; sleep 2
    done ) &
  echo "$cam -> rtsp://mediamtx:8554/$cam"
done
wait
