#!/usr/bin/env bash
# Start the whole virtual patrol prototype. Console: http://localhost:8080
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p var/log
pgrep -x dockerd >/dev/null || (sudo -n true 2>/dev/null; nohup dockerd > var/log/dockerd.log 2>&1 &) ; sleep 3
docker start vp-mediamtx 2>/dev/null || docker run -d --name vp-mediamtx -p 8554:8554 bluenviron/mediamtx:latest
docker start vp-mqtt 2>/dev/null || docker run -d --name vp-mqtt -p 1883:1883 eclipse-mosquitto:2 mosquitto -c /mosquitto-no-auth.conf
pgrep -f "rtsp://localhost:8554/cam" >/dev/null || sim/start_cameras.sh
sleep 3
[ -d .venv ] || { python3 -m venv .venv; .venv/bin/pip install -q -e ".[dev]"; }
[ -f frigate/config.yml ] || .venv/bin/python sim/gen_frigate_config.py
docker start vp-frigate 2>/dev/null || docker run -d --name vp-frigate --network host --shm-size=256m \
  -v "$PWD/frigate:/config" ghcr.io/blakeblackshear/frigate:stable
exec .venv/bin/python -m vpatrol.main "$@"
