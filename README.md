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
| `vpatrol/patrol/checks.py` | Pure rule logic: `camera_online`, `zone_empty`, `max_count`, `scene_matches`; rules outside their window are skipped. |
| `vpatrol/patrol/clock.py` / `scene.py` | Site clock (real or simulated) and reference pictures for `scene_matches`. |
| `vpatrol/describe/` | Seam for a future AI model that describes each exception (none wired yet). |
| `vpatrol/patrol/engine.py` | Scheduler, virtual PTZ (preset = crop of the frame; detections ignored while "moving"), dwell, snapshots, de-duplicated alerts. |
| `vpatrol/store/db.py` | Rounds, checkpoints, alerts, audit log with SHA-256 chain (`/api/audit` verifies it). |
| `vpatrol/reports/daily.py` | Daily PDF: completion, exceptions with snapshots, acknowledgements, audit integrity. |

## Schedules and rules

Everything lives in `config/site.yaml`:

- **windows**: named time ranges in the site timezone, e.g. `after_hours: {start: "19:00", end: "07:00"}`. A window that crosses midnight belongs to the day it starts (`days:` lists start days).
- **tours**: `every_seconds` plus `active: [after_hours, sunday]`. A tour only runs on schedule inside one of its windows; "Run patrol now" always runs.
- **rules per checkpoint**, each optionally limited with `when: late_night`:
  - `camera_online`
  - `zone_empty: driveway` with optional `labels: [person]` (default: any person/vehicle, or lasting motion)
  - `max_count: {zone: driveway, label: car, max: 6}`
  - `scene_matches: corridor_clear` with `max_change: 0.25`: compares the view with a reference picture (e.g. an escape route that must stay clear).

A rule skipped because its window is closed neither raises nor resolves an exception. A passing rule resolves its open exception.

**Reference pictures**: after first start (and whenever the scene is legitimately rearranged), open the console, check the corridor is clear, and press *Capture now* under Reference pictures. Until then the escape-route rule reports "no reference picture".

**Testing at night during the day**: the clock dropdown in the console header simulates 02:00, 06:30, 14:00 or 21:00 (logged in the audit trail). Set it back to *Real time* when done. With the stack running, `python scripts/verify_scenarios.py` plays the night, late-night and daytime scenarios and checks every rule ran or was skipped as scheduled.

**Updating from the first version**: the old database is migrated automatically. Exceptions raised under the old rule names will not be auto-resolved; acknowledge them once.

## Telegram alerts

Every **new** exception is sent to Telegram with its snapshot (repeats of the same open exception are not re-sent). Nothing is sent unless you set it up, and alerts only go to the chat ids you list. Only list people who agreed to receive them.

1. In Telegram, message **@BotFather**, send `/newbot`, follow the prompts, and copy the token it gives you (looks like `123456789:AA...`). Treat it like a password.
2. Open your new bot's chat and press **Start** (a bot cannot message you until you do).
3. Find your chat id: in a browser open `https://api.telegram.org/bot<YOUR TOKEN>/getUpdates` (paste your token in place of `<YOUR TOKEN>`). Find `"chat":{"id":123456789` and copy that number. Send the bot a message first if the page shows an empty list.
4. In the repo folder, copy `.env.example` to `.env` and fill it in (`.env` is never committed):

       VP_TELEGRAM_TOKEN=123456789:AA...
       VP_TELEGRAM_CHATS=123456789

   Several people: `VP_TELEGRAM_CHATS=123456789,987654321`. Optional `VP_PUBLIC_URL=http://<this PC's address>:8080` adds a console link to each alert (only useful if the phone can reach the PC).
5. `docker compose up -d` (no rebuild needed). The console shows "Alerts to Telegram: 1 recipient" with a **Send test message** button.

Safeguards: at most 10 messages per 10 minutes, then one "many exceptions, check the console" notice; a failed send never delays a patrol, shows "LAST SEND FAILED" in the console and is recorded in the audit log (outcome only, never the token or chat ids). While the console clock is simulated, messages are marked "TEST".

## Logins and roles

The console needs a sign-in (the live camera view and snapshots too). Lab mode is the exception: it has no logins and uses its own token.

- **First start:** there is no default account. While no user exists the server prints a one-time setup code in its log. Run `docker compose logs vpatrol`, find the line `FIRST-TIME SETUP ... setup code: ...`, open http://localhost:8080 and create the admin account with that code.
- **Roles:** *operator* can watch, run a patrol now and acknowledge alerts. *admin* can also change the clock, capture reference pictures, send the Telegram test and manage users (Users panel in the console).
- Passwords are 10 to 128 characters and stored only as scrypt hashes. Five wrong passwords lock that username (from that address) for five minutes; 30 wrong attempts of any kind from one address block every login from it for five minutes (this also bounds password-hashing load). Behind one shared address (NAT, proxy) a stranger could therefore delay a sign-in by five minutes, but cannot get in.
- Sessions last 12 hours; signing out, disabling a user or resetting their password ends their sessions. If you serve the console over HTTPS, set `VP_COOKIE_SECURE=1` in `.env`.
- The audit log records the signed-in username for every acknowledge, clock change, capture and user change, plus logins and failed logins (never passwords).
- **Locked out of every admin account:** on the machine running the stack, run `docker compose exec vpatrol python -m vpatrol.auth.reset var/patrol.db`, then `docker compose restart vpatrol` and read the new setup code in the log. Rounds, alerts and the audit log are kept (the reset is audited).

## Editing the patrol schedule

Admins can change patrol **timings** in the console (Schedule panel, "Edit timings"): each time window's start, end and days, and how often each patrol runs and during which windows. Changes apply at once, are saved on the server (they survive restarts and rebuilds, and `config/site.yaml` is not touched) and are written to the audit log with before and after values and who made them. "Restore config file values" goes back to the YAML. Operators can see the schedule but not edit it. Adding or removing windows, patrols, checkpoints or rules is still done in `config/site.yaml`. The shortest interval you can set in the console is 30 seconds. Not available in lab mode.

## Email: alerts and the daily report (optional, off by default)

Alerts can also go to email (with the picture attached), and the daily PDF report can be emailed every morning. Nothing is sent unless you fill in the mail server and list the recipients in `.env` (see `.env.example`); mail goes only to those addresses, each person gets their own message, and the SMTP password stays in `.env`.

- **Alert emails:** set `VP_SMTP_HOST`, `VP_SMTP_FROM` (and `VP_SMTP_USER` / `VP_SMTP_PASSWORD` if your server needs a login) and `VP_EMAIL_ALERTS_TO`. It works alongside Telegram; "Send test message" in the console tests both. For Gmail or Outlook, use an app password.
- **Daily report:** also set `VP_EMAIL_REPORT_TO`; it goes out once a day at `VP_REPORT_TIME` site time (default 07:00), covers the last 24 hours, is not re-sent after a restart, and is retried every 15 minutes (up to 8 times) if the mail server is down. The simulated demo clock never triggers it. Admins can test it with the "Send report now" button.
- Connections use TLS with certificate checks (`starttls` or `ssl`). `VP_SMTP_SECURITY=none` is refused except for a mail server on this machine.
- Every send, success or failure, is written to the audit log (counts and result only, never passwords or addresses).
- Reports and alert pictures can show people. Until real cameras are used, they only show simulated footage; with real footage, only send them to people who are entitled to see it (PDPA).
- Not available in lab mode.

## AI descriptions of alert pictures (optional, off by default)

A small vision model running **on your own machine** can add a one or two sentence description to each new exception ("a person standing near the door"). The picture is sent only to the model container on your own computer. Nothing goes to the internet at patrol time, and the console refuses any address that is not a local service.

- **Turn on:** in your `.env` set `VP_DESCRIBER=ollama`. Start with `docker compose --profile ai up -d --build`, then once run `docker compose exec ollama ollama pull moondream` (about 1.7 GB, needs internet only for that download).
- It runs in the background: the exception and its phone alert appear straight away, and the description is added to the exception in the console when the model finishes (seconds on a strong PC, up to a minute or more on a weak one). The phone alert is not held back for it: when the description is ready, a short second message ("AI description of the alert at ...", naming the camera, check and time) is sent to the same Telegram chats and email recipients. It is a separate message, not a threaded reply, and it counts toward the 10-messages-per-10-minutes limit (if the limit is reached the description is simply not sent; it is still in the console). Alerts re-queued after a restart do not send it.
- Descriptions are written to the audit log. The model is told not to guess identity, age or ethnicity, but small models can be wrong: treat the text as a hint, the picture as the evidence.
- A CPU-only PC is slow and uses extra RAM while describing. If it struggles, leave this off.
- Not available in lab mode. Sending pictures to an outside AI service (for example the Claude API) is a different step that needs a privacy and consent decision first, and is not built.

## Real cameras (optional, off by default)

By default the four cameras are simulated clips. A camera can be switched to a **real** one by giving its RTSP address in `.env`. A small "camera bridge" (`deploy/cameras.sh`) pulls the stream, re-encodes it to the same small picture size as the simulated cameras (768x432, shape kept with black bars if needed; this also copes with H.265 and 4K cameras) and publishes it under the same name, so patrols, rules, Frigate and the console work unchanged. The console marks the cameras the bridge really started with a **REAL** badge (a camera whose address was refused gets no badge and no picture), and the start-up audit entry lists them (names only). A REAL camera that is switched off or unreachable shows NO VIDEO.

**Before you connect anything, read this.** Real footage can show identifiable people. In Singapore the PDPA applies: have the site owner's written approval, a notice on site, a stated purpose and a retention plan. Do not point this at a client's network without their approval. Every patrol checkpoint saves a snapshot; old ones are deleted automatically (see "Deleting old pictures"). Decide with the site owner how long you may keep them before using real footage.

1. On the camera, find its RTSP address. It usually looks like `rtsp://username:password@192.168.1.20:554/stream1` (Hikvision often `/Streaming/Channels/101`, Dahua `/cam/realmonitor?channel=1&subtype=1`; check the camera's manual). Test it first in a player such as VLC. Use a **sub-stream** (low resolution) if the camera has one. Create a view-only camera user if you can.
2. Put it in `.env` (never in the repo): `VP_REAL_FOOTAGE_OK=yes` and `VP_CAM1_URL=rtsp://...` (or CAM2/3/4). A `/` or `@` inside the password must be percent-encoded (`/` becomes `%2F`, `@` becomes `%40`); addresses containing spaces, quotes, backticks, `$` or backslashes are refused (the console log says why). Query strings such as `?channel=1&subtype=1` are fine. Cameras with no address keep their simulated clip, and without `VP_REAL_FOOTAGE_OK=yes` nothing real is connected.
3. `docker compose up -d --build`, then check that the tile shows the camera with a REAL badge. If it says NO VIDEO, run `docker compose logs cameras` (passwords are masked in these logs).
4. Capture the reference pictures again from the real scene, and redraw the zones for that camera in `config/site.yaml` (the sample zones fit the sample clips, not your camera).

Notes: the camera and your PC must be on the same network (Docker Desktop can reach your LAN). A password appears inside the `cameras` container's process list, which only people with Docker access on your PC can see. AI descriptions, Telegram and email send pictures of what the camera sees, so enable them for real footage only with the same approval. Real PTZ movement is a separate, second opt-in: see "Real PTZ". Without it, PTZ presets are virtual crops of the picture. Not available in lab mode.

## Deleting old pictures (retention)

Patrol snapshots older than **30 days** are deleted automatically (at start-up and every 6 hours). Change it with `VP_RETENTION_DAYS` in `.env` (1 to 3650 days, or `off`). A setting that is not understood deletes nothing and shows a warning in the console. Only files the patrol itself wrote are deleted; pictures of a still-open alert are kept until it is closed; reference pictures, the database and the audit log are not touched (the audit log holds text, not pictures). Each clean-up that deletes anything is written to the audit log (counts only). Frigate's own detection pictures are kept 7 days (`deploy/frigate/config.yml`). An old alert whose picture was deleted shows "picture deleted (retention)". A picture dated in the future (clock was wrong) is judged by its change time; if that is also in the future it is kept and the console reports a problem. Emailed reports and Telegram/email alerts already sent are outside this system: they stay in those inboxes and chats. Not available in lab mode (it wipes on reset anyway). Deleting is final; there is no undo.

## Real PTZ: moving a real camera (optional, off by default)

For a REAL camera with pan/tilt/zoom, a patrol checkpoint with a `preset:` can physically move the camera to that saved view (ONVIF `GotoPreset`), wait for it to settle, then judge the picture. Only moving to a preset the camera already has is supported: the system never creates, changes or deletes presets and never moves the camera in any other way. Moving a camera changes what it records, so it needs its own approval, separate from connecting the picture.

1. Save the views on the camera itself (its web page or app) and note each preset's number.
2. In `config/site.yaml`, give the camera `ptz_presets` (names, as for the simulated one) and `ptz_tokens` mapping each name to the camera's preset number, e.g. `ptz_tokens: { left: "1", right: "3" }`. The crop rectangles are ignored for a really moving camera: the whole picture at that view is judged, so redraw its `zones` for what the camera sees at that view and recapture reference pictures after the camera has moved there.
3. In `.env`: `VP_REAL_PTZ_OK=yes`, and for the camera `VP_CAM4_ONVIF_URL` (usually `http://192.168.1.20/onvif/device_service`, check the manual), `VP_CAM4_ONVIF_USER`, `VP_CAM4_ONVIF_PASSWORD` (CAM1 to CAM4 all work; optional `VP_CAM4_ONVIF_PROFILE`, `VP_PTZ_SETTLE_S`). The camera must also be a REAL camera (see above). The address must be on your local network (private IP, a name without dots or `.local`); anything else is refused, and the console log says why (it never prints passwords).
4. `docker compose up -d --build`. The camera tile shows a **PTZ** badge. If the camera cannot be moved, the checkpoint raises an alert "ptz_move" instead of judging a view it cannot be sure of.

Notes: the ONVIF password lives in the patrol app's environment (unlike the picture address, which only the camera bridge sees); use a camera user restricted as far as the camera allows. The camera clock should be roughly right (ONVIF logins include a timestamp). Tested only against a simulated ONVIF camera; real cameras differ, so try one camera first, with someone watching, outside patrol hours. Not available in lab mode.

## Lab mode (hosted course sandbox)

A small, separate stack for teaching: no ffmpeg, MediaMTX, MQTT or Frigate, and **nothing changes in normal use**. Everything here is off unless `VP_LAB_MODE=1`, and the normal `docker compose up` is untouched.

    VP_LAB_TOKEN=<16+ random characters>  docker compose -f docker-compose.lab.yml up -d --build

(or put `VP_LAB_TOKEN=...` in `.env`). Without a token the lab refuses to start. Console: http://localhost:8080.

- **Two containers:** `vpatrol` (engine, console, lab endpoints, scripted detector) and `camera-feed` (serves still pictures). Stopping `camera-feed` makes all cameras go offline and the next patrol raise `camera_online` exceptions; starting it again recovers. That is the container exercise for Session 2.
- **Scenarios** feed the scripted detector, so the real engine, rules, alerts and audit log do the rest: `person_at_gate` (a person in the carpark driveway), `camera_offline` (lobby camera dies), `clear` (stops any scenario). One runs at a time, each stops itself after its duration (default 180 s).
- **Endpoints**, all needing header `X-Lab-Token: <token>`:
  - `GET /api/lab/scenarios` and `POST /api/lab/scenarios/{name}` (optional `{"duration_s": 5..900}`; 404 unknown, 409 one already running)
  - `POST /api/lab/reset`: back to the starting state in well under a second (wipes rounds, alerts, snapshots, scenarios, reference pictures, restores real time and starts a fresh audit chain; reference pictures are then re-seeded so a fresh lab patrols clean)
  - `GET /api/lab/checks`: named true/false facts for the learning page, computed from the audit log: `lab_started`, `scenario_started:<name>`, `detection_seen`, `alert_raised`, `alert_acknowledged`, `camera_offline_alert`, `round_completed`, `fast_forward_used`, `alert_after_scenario:<name>`; plus an ordered `events` list. No personal data.
  - `POST /api/clock` with `{"simulate": "21:00", "speed": 600}` runs the site clock fast from a start time (needs the token; not available outside lab mode). Patrol intervals stay in real seconds.
- **No outbound network calls:** Telegram settings are ignored, the picture feed must be a compose service on the lab network, and the lab network is not published except the console port.
- **Check it all:** `python scripts/lab_roundtrip.py` starts the lab stack, plays Sessions 1 and 2, a fast-forwarded patrol and a reset, and prints PASS/FAIL per step plus the measured idle CPU/memory and reset time.
- Pictures in `lab/stills/` are the first (empty) frame of the sample videos (CC BY 4.0); regenerate with `python scripts/make_stills.py`.
- `docker-compose.lab.yml` also declares `mediamtx`, `cameras`, `mqtt` and `frigate` under profiles (`video`, `detection`) for later sessions. They are not wired into lab mode yet.

## Checks

    .venv/bin/python -m pytest -q && .venv/bin/ruff check vpatrol tests && .venv/bin/mypy vpatrol

## Known limits

- Frigate on CPU (no GPU here): fine for 4 cameras at 5 fps, about 70% of 4 cores.
- Alerts go to the console and, if configured, Telegram. No email yet. Alerts are not re-sent if nobody acknowledges them.
- Real PTZ: ONVIF GotoPreset only, tested against a simulated camera. Real cameras: see "Real cameras" (old pictures are deleted automatically, see "Deleting old pictures").
- Logins are local to this console (no single sign-on, no two-factor yet).

## Going live

See [docs/go-live.md](docs/go-live.md): email setup, the checklist before a real camera, and draft privacy paperwork.
