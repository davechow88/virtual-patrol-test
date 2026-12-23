# Orchestration: how this project is built

Written 2026-12-11 so another session (or person) can pick up the process without this conversation.
The code is the source of truth for *what* exists; this file is about *how work is organised*.

## Roles and models

| Role | Does | Model to use (history) |
|---|---|---|
| **David** (owner) | Decides at gates; approves anything that reaches real people, real cameras or real footage; runs the system on his Windows PC | n/a |
| **Orchestrator** (the main Claude Code session) | Plans each feature, builds it, runs the verification, launches the checker, fixes findings, commits and pushes, reports to David | Sonnet 5.6 (history: Opus 5.5, then Sonnet 5.5) |
| **Builder** | Writes code and its own tests. In practice the orchestrator is the builder | same as orchestrator |
| **Checker** | Independent review of a finished feature, in a fresh context (a sub-agent) | Opus 5.5; optional extra pass with Fable 5.2 for high-risk work (real cameras, real footage, PTZ). Rule: use a *different* model from the builder (history: Sonnet for passes 1 to 3, then Opus) |
| **Researcher + reviewer pair** | David's idea: research and review before writing a spec | Not used yet. The project went straight to a quick prototype. Use it before large or risky features (real cameras, AI descriptions) |

## Flow for each feature

1. **Plan** in plain words and say what David must decide or provide (accounts, recipients, consent).
2. **Build** a vertical slice end to end (config, logic, API, console, README), with tests.
3. **Verify** (all must be green before the checker starts):
   - `.venv/bin/python -m pytest -q`
   - `.venv/bin/ruff check vpatrol tests scripts`
   - `.venv/bin/mypy vpatrol`
   - run it live in Docker Compose and, for scheduling/rules, `python scripts/verify_scenarios.py`
4. **Check** (see rules below).
5. **Fix** every proven finding, rerun step 3.
6. **Commit and push** to `main` of `davechow88/virtual-patrol-test` (private). Commit messages end with the attribution lines the session is given.
7. **Report to David** in plain language: what is new, what the checker found, what he must do (usually: `git pull`, `docker compose up -d --build`, plus any one-time setup).
8. **Update the memory note** (`project_virtual_patrol_factory.md`) with status and decisions.

## Builder/checker rules

- The checker **only reports**. It never edits existing files.
- Every finding must come with a **failing test or exact reproduction**. No proof, no finding.
- The checker may **create only** new files named `tests/test_checker_<topic>_*.py`. After fixing, those tests stay in the suite as regression tests (adjust a test only if the fix legitimately changes the contract, and say so).
- The checker does not start servers, touch the live stack, or use the network.
- Report format: numbered findings with severity (high/med/low), file:line, one-line description, failing test name; plus the full-suite result and what it checked and dropped.
- **Maximum 3 rounds** of build, check, fix per feature; if findings still remain after round 3, stop and escalate to David.
- Prior passes: pass 1 prototype (15 findings), pass 2 schedules/rules (5), pass 3 Telegram (5), pass 4 lab mode (9, Opus; Stage 2). All fixed.

## Hard constraints (from David)

- **No connection to real cameras or client networks without his approval, each time.**
- **No real footage of identifiable people** (PDPA). Simulated or licensed footage only (current videos: Intel IoT DevKit samples, CC BY 4.0).
- **No secrets in the repo or Notion.** Tokens live in a local `.env` on David's PC (gitignored, dockerignored). Never log or return them.
- **Alerts to real people are one-way doors.** Nothing is sent unless David configured the recipients; only list people who agreed.
- AI descriptions that send footage off-site need a deliberate decision first (cloud API versus local model; PDPA and client consent).
- Do not create a Notion hub or install pstack without confirming with David.
- Never fabricate results: report failing tests and skipped steps as they are.

## Project state (2026-12-11)

Done and pushed: prototype (MediaMTX + Mosquitto + Frigate + patrol engine + console, 4 simulated cameras, Compose packaging for Windows); #1 schedules, time windows, rules, reference pictures, simulated clock; #2 Telegram alerts (opt-in); **Stage 2 lab mode** (see below).

### Stage 2: lab mode (brief from the course-planning session, approved by David 2026-12-14)

Built per the brief (everything off unless `VP_LAB_MODE=1`; normal `docker compose up` unchanged). See README "Lab mode".
- `ScriptedDetector` (`--detector scripted`), scenarios `person_at_gate` / `camera_offline` / `clear`, fast-forward clock (`speed` on `/api/clock`), `POST /api/lab/reset`, `GET /api/lab/checks`, token-protected (`X-Lab-Token`, from `VP_LAB_TOKEN`, refuses to start without it), `docker-compose.lab.yml`, `scripts/lab_roundtrip.py`.
- **Section 6 decision (stoppable component):** a separate tiny `camera-feed` container serves the still pictures and the scripted detector fetches them over HTTP. Stopping it takes all cameras offline (console picture 503, `camera_online` exceptions on the next patrol); starting it recovers. Chosen over splitting the engine out (option a) because it is the simplest thing that keeps the console up, needs no ffmpeg/MediaMTX/Frigate, and costs about 12 MiB and 0.1% CPU. The learner-facing start/stop belongs to the launcher; the learner never gets the Docker socket.
- Lab starting state seeds the reference pictures from the stills (found by the round-trip: an unseeded lab raised an unrelated "no reference picture" exception on every patrol).
- **Measured** (Docker in the sandbox, 2026-12-14): idle lab (scheduled patrol running, nobody using it) about 0.5% of one core and 92 MiB peak in total (vpatrol 80, camera-feed 12); reset 0.01 s; image 622 MB. Round-trip: all steps PASS.
- **Checker pass 4 (Opus), 9 findings, all fixed:** feed poller used proxy env vars; feed URL guard accepted dotless public IP spellings (now service names or loopback only); scenario start / clock change racing a reset left orphaned state (now serialised by a lab mutex); `alert_after_scenario` ticked for another scenario's alert; malformed body got 422 before the token check; camera-feed had no read timeout or connection cap; Frigate runtime secrets (`.jwt_secret` etc.) were tracked in git and copied into the image (now untracked, ignored, and excluded from the image).
- **Open decision for David before the repo is made public:** old commits still contain the Frigate `.jwt_secret` files. Publish from a fresh history, or rewrite history. Not done here (a force-push is destructive).
- Not in this stage (as briefed): launcher, accounts, learning page, payments, scenarios for Sessions 3-8. Lab endpoint names and shapes are the launcher's interface: keep them stable and tell David if one must change.

Agreed order of what is next:
1. ~~**#5 login and roles**~~ DONE, see README "Logins and roles" (operator acknowledges exceptions; admin changes settings; audit log records real user names)
2. ~~**Console schedule editor**~~ DONE (timings only, audited, admin only, saved in the database); see README "Editing the patrol schedule"
3. ~~**#4 AI descriptions**~~ local model (Ollama) built, opt-in, background; Claude API deliberately NOT built (needs a PDPA/consent decision by David)
4. **#3 real cameras**: RTSP bridge DONE (README "Real cameras"; tested only against a fake camera). ONVIF PTZ (GotoPreset only) built, tested only against a fake camera (README "Real PTZ"). Automatic deletion of old snapshots DONE (README "Deleting old pictures"). Any real connection needs David's approval each time.
5. ~~**#6 emailed daily report; email alerts**~~ DONE (SMTP, opt-in via .env; see README "Email"). Roadmap complete

## Where things are

- `README.md`: running it on Windows/Mac/Linux, schedules and rules, Telegram setup.
- `config/site.yaml`: cameras, zones, windows, tours, rules. Changing it needs `docker compose up -d --build`.
- `vpatrol/`: `contracts.py` (shared types and config schema; modules talk only through it), `detection/`, `patrol/` (engine, checks, clock, scene), `store/db.py` (SQLite + SHA-256 audit chain), `notify/`, `describe/`, `reports/`, `api/` (FastAPI + console).
- `tests/`: `site_test.yaml` pins the test config so demo-config edits don't break tests; `test_checker_*` files came from checkers.
- `scripts/verify_scenarios.py`: night, late-night and day scenarios against a running stack.

## Sandbox notes (for the cloud session)

- Start the Docker daemon manually: `nohup dockerd &`.
- The app image has no apt (the package mirror is blocked); the cameras service uses `linuxserver/ffmpeg`.
- Building inside the sandbox needs the proxy CA and `--network host` plus the proxy build args (use a scratch copy of the repo with the CA added; do not commit that change). If Docker Hub answers 429 for the base image, build with `DOCKER_BUILDKIT=0` to use the cached one.
- Port 8080 is shared: stop the normal stack (`docker compose down`) before the lab stack (`-f docker-compose.lab.yml`).
- The sandbox cannot reach `api.telegram.org`, so Telegram is tested against a fake server only. The first real test is David's.

**Whole-code bug hunt (2026-12-14):** three Opus checkers (integration/upgrade, security, Windows/ops) plus a one-hour soak test (flat ~110 MB, 14 threads, no growth beyond pictures and database rows). 17 findings fixed; deferred: app image still runs as root (a non-root user could not write the existing data volume on upgrade; needs a chown-then-drop entrypoint). Frigate image is now pinned to 0.18.4 (was `stable`).
