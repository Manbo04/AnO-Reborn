# Nation pages: the main pages load for a new player

After signup the main pages (nation, provinces, market, mechanics wiki, countries, coalitions, wars, military, account, store, leaderboard) render without server errors.

## Sub-features

- `pages-core` nation, provinces, market.
- `pages-wiki` the `/mechanics/*` explainer pages.
- `pages-social` countries, coalitions, wars, military.

## How to get to it (user POV)

- Use the top navigation after logging in, or open the path directly.

## Driving it with drive.py

Preconditions: front-door completed in the same run (the script does this automatically).

- **Each path.** `GET <path>` returns 200 (or 302 when a page redirects a brand-new nation, for example to onboarding) and the body does not contain `Traceback` or `Internal Server Error`.
- Paths: `/my_country /provinces /market /marketoffer/ /mechanics /mechanics/revenue /mechanics/resources /mechanics/war /countries /coalitions /wars /military /account /statistics /rankings`.
- Run: `python3 .cursor/skills/verify-ano/scripts/drive.py nation-pages`.

## Gotchas

- `/country` redirects to `/my_country`, which redirects to the player's own `/country/id=<n>` page: the script follows same-site redirects and records every hop; the final page must be 200.\n- `/store` returns 404 here by design (`_store_accessible()` gate in `app_core/store/routes.py`), so it is not mapped.\n- A 302 passes by design; the evidence records the `Location` so a regression to an error redirect is visible in `compare-evidence.sh`.
- Pages are rendered with signup-time data (no ticks ran), so empty states are what you see.
- Template pairs (`*_v2.html`) are chosen per page by `THEME_V2_PAGES`; `launch.sh` sets it to the production value (copied from the homelab prod env on 2026-12-18), so the v2 templates are what is exercised. Re-copy the value if prod changes.
