# Virtual Patrol (prototype)

Scheduled "virtual guard tours" over 4 simulated CCTV cameras: every round visits each
checkpoint, waits a dwell time, checks the view, saves a snapshot, raises exceptions,
and writes everything to a tamper-evident audit log. A daily PDF report summarises it.

**Internal prototype. Simulated cameras only.** Test footage: Intel IoT DevKit sample videos,
CC BY 4.0 (see `sim/footage/LICENSE-intel-sample-videos.txt`).

## Run it (Windows, Mac or Linux)

You need **Docker Desktop** (on Windows, with the WSL 2 backend, which is the default) and about
12 GB of free disk. The first start downloads Frigate (about 8.7 GB).

```
git clone https://github.com/davechow88/virtual-patrol-test.git
cd virtual-patrol-test
docker compose up -d --build
```

Then open **http://localhost:8080**. The first patrol round starts about 10 seconds after the
console comes up and repeats every 2 minutes; press **Run patrol now** for an extra one.

| Command | What it does |
|---|---|
| `docker compose ps` | Check all 5 services are up |
| `docker compose logs -f vpatrol` | Watch patrol rounds and alerts |
| `docker compose down` | Stop everything (patrol history is kept in a Docker volume) |
| `docker compose down -v` | Stop and wipe patrol history |

Frigate's own UI is at https://localhost:8971; its first-run admin password is printed in
`docker compose logs frigate`.

### Developing on Linux without Compose

    ./run.sh                    # host networking, console at http://localhost:8080
    ./run.sh --detector lite    # no Frigate: OpenCV motion + HOG person detector

## How it fits together

```
sim/footage/*.mp4 --ffmpeg loop--> MediaMTX (rtsp://localhost:8554/camN)
                                      |                     |
                               Frigate (CPU detector)   vpatrol frame readers
                                      | MQTT frigate/events      |
                                      v                         v
                         vpatrol.detection.frigate  ->  CameraState per camera
                                                           |
              config/site.yaml (cameras, zones, PTZ presets, tours)
                                                           v
               vpatrol.patrol.engine: rounds -> checkpoints -> checks -> alerts
                                                           |
                               vpatrol.store (SQLite + hash-chained audit log)
                                                           |
                   vpatrol.api: console, REST API, /api/reports/daily.pdf
```

| Module | Job |
|---|---|
| `vpatrol/contracts.py` | Shared types and config schema. Modules talk only through these. |
| `vpatrol/detection/` | `frigate.py` (default) or `lite.py`. Both give per-camera detections and frames. |
| `vpatrol/patrol/checks.py` | Pure check logic: `camera_online`, `zone_empty` (persons/vehicles, sustained motion). |
| `vpatrol/patrol/engine.py` | Scheduler, virtual PTZ (preset = crop of the frame; detections ignored while "moving"), dwell, snapshots, de-duplicated alerts. |
| `vpatrol/store/db.py` | Rounds, checkpoints, alerts, audit log with SHA-256 chain (`/api/audit` verifies it). |
| `vpatrol/reports/daily.py` | Daily PDF: completion, exceptions with snapshots, acknowledgements, audit integrity. |

## Checks

    .venv/bin/python -m pytest -q && .venv/bin/ruff check vpatrol tests && .venv/bin/mypy vpatrol

## Known limits

- Frigate on CPU (no GPU here): fine for 4 cameras at 5 fps, about 70% of 4 cores.
- Alerts appear in the console only; no Telegram/email (would be a one-way door: needs approval).
- Virtual PTZ only; real ONVIF PTZ not wired.
- No login on the console.
