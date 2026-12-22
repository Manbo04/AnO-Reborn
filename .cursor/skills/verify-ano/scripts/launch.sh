#!/usr/bin/env bash
# Start an isolated AnO instance for verification. See ../SKILL.md.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(readlink -f "${ANO_VERIFY_REPO:-$HERE/../../../..}")
HOME_DIR=${ANO_VERIFY_HOME:-$HOME/.cache/ano-verify}
PGPORT=55433; APPPORT=18090
mkdir -p "$HOME_DIR"

own() { [ -n "$(docker ps -q -f "name=^$1\$")" ]; }
port_free() { ! (ss -ltn "( sport = :$1 )" | grep -q LISTEN); }
for pair in "verify-ano-pg:$PGPORT" "verify-ano-app:$APPPORT"; do
  n=${pair%%:*}; p=${pair##*:}
  if ! own "$n" && ! port_free "$p"; then echo "REFUSING: port $p is held by something that is not $n"; exit 2; fi
done

docker rm -f verify-ano-app >/dev/null 2>&1 || true
if ! own verify-ano-pg; then
  docker rm -f verify-ano-pg >/dev/null 2>&1 || true
  docker run -d --name verify-ano-pg --memory 768m -p 127.0.0.1:$PGPORT:5432 \
    -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=anoverify postgres:17-trixie >/dev/null
fi
for i in $(seq 1 30); do docker exec verify-ano-pg pg_isready -U postgres -d anoverify >/dev/null 2>&1 && break; sleep 1; done

PYRUN=(docker run --rm --network host --memory 1500m -v "$REPO":/app -v "$HOME_DIR/venv":/venv -v "$HOME_DIR/pip":/root/.cache/pip -w /app
  -e DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:$PGPORT/anoverify -e PG_HOST=127.0.0.1 -e PG_PORT=$PGPORT
  -e PG_USER=postgres -e PG_PASSWORD=postgres -e PG_DATABASE=anoverify -e PGSSLMODE=disable -e SECRET_KEY=verify-secret
  -e ENVIRONMENT=DEV -e PATH=/venv/bin:/usr/local/bin:/usr/bin:/bin)
if [ ! -x "$HOME_DIR/venv/bin/gunicorn" ]; then
  mkdir -p "$HOME_DIR/venv" "$HOME_DIR/pip"
  "${PYRUN[@]}" python:3.10-slim bash -c "python -m venv /venv && pip install -q -r requirements.txt"
fi
"${PYRUN[@]}" python:3.10-slim bash -c "python scripts/load_schema_snapshot.py >/dev/null && python scripts/apply_all_pending_migrations.py --strict >/dev/null"

docker run -d --name verify-ano-app --network host --memory 1500m -v "$REPO":/app -v "$HOME_DIR/venv":/venv -w /app \
  -e DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:$PGPORT/anoverify -e PG_HOST=127.0.0.1 -e PG_PORT=$PGPORT \
  -e PG_USER=postgres -e PG_PASSWORD=postgres -e PG_DATABASE=anoverify -e PGSSLMODE=disable -e SECRET_KEY=verify-secret \
  -e ENVIRONMENT=DEV -e THEME_V2_PAGES=account,coalition,coalition_invites,coalitions,countries,country,createprovince,establish_coalition,find_targets,intelligence,market,marketoffer,mass_purchase,messages,military,my_offers,rankings,recruitments,statistics,store,trade_agreements,treaties,upgrades,wars,province,provinces -e ANO_BOOT_DONE=1 -e PATH=/venv/bin:/usr/local/bin:/usr/bin:/bin \
  -l ano.verify.repo="$REPO" python:3.10-slim gunicorn --bind 127.0.0.1:$APPPORT --workers 1 --threads 8 wsgi:app >/dev/null

for i in $(seq 1 60); do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:$APPPORT/health)" = 200 ] \
     && curl -s http://127.0.0.1:$APPPORT/signup/ | grep -q 'name="csrf_token"'; then
    echo "READY http://127.0.0.1:$APPPORT  repo=$REPO"; exit 0
  fi
  sleep 2
done
echo "NOT READY after 120s"; docker logs --tail 20 verify-ano-app; exit 1
