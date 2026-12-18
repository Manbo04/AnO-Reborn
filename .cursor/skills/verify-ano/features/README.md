# Affairs and Order verification map

Maintained source for verifying what a player can do. Read this index, then use the matching feature file as the recipe. Launch and drive with the scripts in `../scripts/` (see `../SKILL.md`).

## Baseline preconditions

- `launch.sh` printed `READY`; `doctor.sh` exits 0 and names the commit you intend to test.
- The database is the production schema snapshot plus `db/test_seed.sql` (accounts 1 and 16) and nothing else; every run creates its own player (`verify` + 8 random characters).
- Instance is `http://127.0.0.1:18090`. Never drive production (`affairsandorder.org`) or the homelab prod stack (`anoprod-*`).

## Driving conventions

- Real routes only: forms are fetched first and their `csrf_token` is submitted, exactly like a browser.
- Assert on the page content a player sees (their nation name, form fields) **and** on Postgres rows; a 200 is not proof.
- One player per run. Do not reuse usernames; do not edit rows to create state.
- Pages that need a tick (revenue, population) show signup-time values here; Celery is not running.

## Proof and skip reporting

- Evidence per run: `steps.jsonl`, `db-before.txt`, `db-after.txt`, `app.log`, `commit.txt` in the evidence dir.
- A refactor is proven by running `drive.py all` on the base and the change and `compare-evidence.sh` reporting `SAME BEHAVIOR`.
- A feature whose precondition cannot be met reports FAIL with the unmet precondition; it is never softened to pass.

## Features

| Feature | File | Driven by `drive.py` |
|---|---|---|
| Front door: sign up, log in, see your nation | [front-door.md](front-door.md) | `front-door` |
| Nation pages: every main page loads for a new player | [nation-pages.md](nation-pages.md) | `nation-pages` |
| Market: browse and post offers | [market.md](market.md) | page loads only (offer posting not yet driven) |
| Wars: declare and fight | [wars.md](wars.md) | not driven (needs a second nation in range) |
