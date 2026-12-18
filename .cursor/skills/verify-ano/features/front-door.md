# Front door: sign up, log in, see your nation

A new visitor creates an account through the signup form, lands on their nation page, and can later log in again with the same credentials.

## Sub-features

- `signup` creates the user, a starting province and a stats row.
- `login` accepts the credentials and redirects into the game.
- `nation-landing` shows the player's own nation name on `/country`.

## How to get to it (user POV)

- Open `/signup/`, fill username, email, password, confirmation, tick the terms box, submit.
- Open `/login/`, enter username and password.

## Driving it with drive.py

Preconditions: `doctor.sh` exits 0.

- **Signup page.** `GET /signup/` returns 200 with a hidden `csrf_token` and inputs `username`, `email`, `password`, `confirmation`.
- **Submit.** `POST /register/email` with those fields plus `continent=1`, `terms_agree=1` returns 302 to `/country?briefing=start`.
- **Landing.** `GET /country?briefing=start` redirects to `/my_country` and then to the player's own nation page; the final page returns 200 and contains the new username.
- **Log in again.** Clear cookies, `GET /login/` (csrf), `POST /login/` returns 302; `GET /country` contains the username.
- **Side effects.** In Postgres: exactly 1 `users` row with that username, 1 `provinces` row and 1 `stats` row for that id.
- Run: `python3 .cursor/skills/verify-ano/scripts/drive.py front-door`.

## Gotchas

- At signup the app logs `log_login_event failed ... login_events_user_id_fkey` (the login-event insert runs before the user row is visible). The signup still succeeds and the next real login records its event. Observed 2026-12-18 on master `f4981f3`; tracked as a finding, not asserted here.
- Usernames are capped at 20 characters; the generated `verify`+8 name fits.
- Discord/Google OAuth buttons are present but unconfigured here; not driven.
