#!/bin/sh
# Puts one video stream per camera into MediaMTX as rtsp://mediamtx:8554/<cam>.
#  - Default: loops the sample clip (simulated camera).
#  - Real camera: if VP_<CAM>_URL is set (e.g. VP_CAM1_URL=rtsp://user:pass@192.168.1.20:554/stream1 in .env)
#    AND VP_REAL_FOOTAGE_OK=yes, that camera's stream is pulled from the URL instead, re-encoded to a small
#    H.264 picture (default 768x432, aspect ratio kept) and published under the same name, so the rest of the
#    system sees no difference. Real footage can show identifiable people (PDPA): see README, Real cameras.
# Restarts a stream if it dies.
# Tell the console which cameras are really connected (names only, never addresses).
STATE="${VP_BRIDGE_STATE:-/state/real_cameras}"
( : > "$STATE" ) 2>/dev/null || true
trap 'trap - TERM INT; kill $(jobs -p) 2>/dev/null; exit 0' TERM INT      # stop cleanly (as PID 1 the shell would otherwise ignore SIGTERM)
cd /footage
W="${VP_CAM_WIDTH:-768}"; H="${VP_CAM_HEIGHT:-432}"
case "$W$H" in *[!0-9]*) echo "VP_CAM_WIDTH/VP_CAM_HEIGHT must be numbers"; exit 1;; esac
for f in cam*.mp4; do
  cam="${f%%_*}"
  var="VP_$(echo "$cam" | tr 'a-z' 'A-Z')_URL"
  url="$(printenv "$var")"
  if [ -z "$url" ]; then
    ( while true; do
        ffmpeg -hide_banner -loglevel error -re -stream_loop -1 -i "$f" \
          -c:v libx264 -preset ultrafast -tune zerolatency -g 24 -an \
          -f rtsp -rtsp_transport tcp "rtsp://mediamtx:8554/$cam"
        echo "$cam stream stopped; restarting in 2s"; sleep 2
      done ) &
    echo "$cam -> rtsp://mediamtx:8554/$cam (simulated clip)"
    continue
  fi
  if [ "$VP_REAL_FOOTAGE_OK" != "yes" ]; then
    echo "$cam: $var is set but VP_REAL_FOOTAGE_OK=yes is not. Real cameras are NOT connected. Read README 'Real cameras' first."
    continue
  fi
  case "$url" in rtsp://*|rtsps://*) ;; *) echo "$cam: $var must start with rtsp:// or rtsps://. Not connected."; continue;; esac
  case "$url" in *[[:space:]\"\'\`\$\\]*) echo "$cam: $var has spaces, quotes, backticks, \$ or backslashes, which a camera address cannot contain. Not connected."; continue;; esac
  rest="${url#*://}"
  case "$rest" in */*@*) echo "$cam: $var has an @ after a / (a / in the password must be written %2F, an @ %40). Not connected."; continue;; esac
  ( echo "$cam" >> "$STATE" ) 2>/dev/null || true
  ( while true; do
      ffmpeg -hide_banner -loglevel error -rtsp_transport tcp -timeout 10000000 -i "$url" \
        -vf "fps=10,scale=${W}:${H}:force_original_aspect_ratio=decrease,pad=${W}:${H}:(ow-iw)/2:(oh-ih)/2" \
        -c:v libx264 -preset ultrafast -tune zerolatency -g 24 -an \
        -f rtsp -rtsp_transport tcp "rtsp://mediamtx:8554/$cam" 2>&1 | sed -u 's#://[^/ ]*@#://***@#g'
      echo "$cam: real camera stream stopped; retrying in 5s"; sleep 5
    done ) &
  echo "$cam -> rtsp://mediamtx:8554/$cam (REAL camera, re-encoded to ${W}x${H})"
done
wait
