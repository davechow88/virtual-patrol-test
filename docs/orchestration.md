# Orchestration: how this project is built

Written 2026-12-11 so another session (or person) can pick up the process without this conversation.
The code is the source of truth for *what* exists; this file is about *how work is organised*.

## Roles and models

| Role | Does | Model used so far |
|---|---|---|
| **David** (owner) | Decides at gates; approves anything that reaches real people, real cameras or real footage; runs the system on his Windows PC | n/a |
| **Orchestrator** (the main Claude Code session) | Plans each feature, builds it, runs the verification, launches the checker, fixes findings, commits and pushes, reports to David | Opus 5.5, then Sonnet 5.5 (changed mid-project by David) |
| **Builder** | Writes code and its own tests. In practice the orchestrator is the builder | same as orchestrator |
| **Checker** | Independent review of a finished feature, in a fresh context (a sub-agent) | Sonnet for passes 1 to 3; Opus for the Telegram pass. Rule: use a *different* model from the builder when possible |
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
- Prior passes: pass 1 prototype (15 findings), pass 2 schedules/rules (5), pass 3 Telegram (5). All fixed.

## Hard constraints (from David)

- **No connection to real cameras or client networks without his approval, each time.**
- **No real footage of identifiable people** (PDPA). Simulated or licensed footage only (current videos: Intel IoT DevKit samples, CC BY 4.0).
- **No secrets in the repo or Notion.** Tokens live in a local `.env` on David's PC (gitignored, dockerignored). Never log or return them.
- **Alerts to real people are one-way doors.** Nothing is sent unless David configured the recipients; only list people who agreed.
- AI descriptions that send footage off-site need a deliberate decision first (cloud API versus local model; PDPA and client consent).
- Do not create a Notion hub or install pstack without confirming with David.
- Never fabricate results: report failing tests and skipped steps as they are.

## Project state (2026-12-11)

Done and pushed: prototype (MediaMTX + Mosquitto + Frigate + patrol engine + console, 4 simulated cameras, Compose packaging for Windows); #1 schedules, time windows, rules, reference pictures, simulated clock; #2 Telegram alerts (opt-in).

Agreed order of what is next:
1. **#5 login and roles** (operator acknowledges exceptions; admin changes settings; audit log records real user names)
2. **Console schedule editor** (timings only, audited). David decided it comes *after* #5.
3. **#4 AI descriptions** (a `Describer` seam and an alert `description` field already exist; model choice undecided)
4. **#3 real RTSP/ONVIF cameras and PTZ** (needs David's approval before any real connection)
5. **#6 emailed daily report**; email alerts

## Where things are

- `README.md`: running it on Windows/Mac/Linux, schedules and rules, Telegram setup.
- `config/site.yaml`: cameras, zones, windows, tours, rules. Changing it needs `docker compose up -d --build`.
- `vpatrol/`: `contracts.py` (shared types and config schema; modules talk only through it), `detection/`, `patrol/` (engine, checks, clock, scene), `store/db.py` (SQLite + SHA-256 audit chain), `notify/`, `describe/`, `reports/`, `api/` (FastAPI + console).
- `tests/`: `site_test.yaml` pins the test config so demo-config edits don't break tests; `test_checker_*` files came from checkers.
- `scripts/verify_scenarios.py`: night, late-night and day scenarios against a running stack.

## Sandbox notes (for the cloud session)

- Start the Docker daemon manually: `nohup dockerd &`.
- The app image has no apt (the package mirror is blocked); the cameras service uses `linuxserver/ffmpeg`.
- Building inside the sandbox needs the proxy CA and `--network host` plus the proxy build args (use a scratch copy of the repo with the CA added; do not commit that change).
- The sandbox cannot reach `api.telegram.org`, so Telegram is tested against a fake server only. The first real test is David's.
