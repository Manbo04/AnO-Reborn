---
name: verify-ano
description: Launch an isolated Affairs and Order (AnO) game instance (Flask + throwaway Postgres built from the production schema), drive the real web UI over HTTP as a new player, and capture evidence. Use to prove a code change works or that a refactor preserved behavior, before any PR to AnO-Reborn.
---

# verify-ano

Surface: the Flask web app (server-rendered Jinja pages + JSON endpoints). A player touches it in a browser; this skill drives the same routes with `requests` and a cookie jar (CSRF tokens are read from the real forms). Everything runs on a machine with Docker (the homelab "vivobook" in practice), never against production.

## Launch
```bash
bash .cursor/skills/verify-ano/scripts/launch.sh            # code under test = this checkout
ANO_VERIFY_REPO=/path/to/other/checkout bash .../launch.sh  # or another worktree
```
What it does (idempotent, ~1 min first run, ~15 s after): starts `verify-ano-pg` (postgres:17, 127.0.0.1:55433, disposable), creates the Python 3.10 venv from `requirements.txt` once (cached in `${ANO_VERIFY_HOME:-$HOME/.cache/ano-verify}`), wipes and loads the production schema snapshot (`db/`), applies all migrations strictly, starts `verify-ano-app` (gunicorn, 127.0.0.1:18090). It prints `READY` only when `/health` is 200 **and** `/signup/` serves the form with a CSRF token. Seed data comes from `db/test_seed.sql` (accounts 1 and 16, one province); players are created through the real signup route, not SQL.

Ports 55433 and 18090 are fixed, so two instances cannot run side by side. `launch.sh` refuses to start if either port is held by something that is not its own container.

## Doctor (read-only)
```bash
bash .cursor/skills/verify-ano/scripts/doctor.sh
```
Reports: containers up, app container's mounted repo and its git commit (is this the code you think you are testing?), `/health`, DB reachable with table count. Exit 0 = worth driving.

## Drive
```bash
python3 .cursor/skills/verify-ano/scripts/drive.py all            # every mapped feature
python3 .cursor/skills/verify-ano/scripts/drive.py front-door     # one feature
```
`drive.py` runs inside the app container (it needs `requests`), writes a JSON record per step to the evidence dir, and exits non-zero on the first failed check. Features and what proves each are in `features/README.md`. A new player is created per run (`verify<random>`), so runs never collide.

## Evidence
Evidence goes to `${ANO_VERIFY_EVIDENCE:-$HOME/ano-verify-evidence}/<UTC timestamp>/`: `steps.jsonl` (request, status, key assertions), `db-before.txt` / `db-after.txt` (row counts and the new player's rows), `app.log` (container log), `commit.txt`. Cleanup never deletes this directory.

Proof standards: drive the real routes a player uses (signup form, login form, pages, market form); never call internal functions or edit rows to set up state; record the action and the state after it; check side effects in Postgres alongside the HTML (a page rendering is not proof a row was written); mocks only for external systems (Discord, email), which this instance leaves unconfigured. A refactor proof is a **diff**: run `drive.py all` on the base commit and on the change, then `scripts/compare-evidence.sh <dirA> <dirB>`; status codes, assertions and DB deltas must match.

## Cleanup
```bash
bash .cursor/skills/verify-ano/scripts/cleanup.sh
```
Stops and removes only `verify-ano-app` and `verify-ano-pg` by name, never by pattern. Keeps the venv cache and all evidence.

## Known limits
- Celery (ticks, revenue) is not started: pages reflect state at signup time. Anything that needs a tick must be driven by calling the tick through its Celery task in a separate run, and is not covered here.
- Redis is not started; Flask-Limiter falls back to in-memory counters (one worker).
- Discord/OAuth/email flows are unconfigured and out of scope.
