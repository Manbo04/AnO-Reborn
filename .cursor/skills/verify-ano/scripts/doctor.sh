#!/usr/bin/env bash
# Read-only: is the verification instance worth driving?
HERE=$(cd "$(dirname "$0")" && pwd); fail=0
chk() { if eval "$2" >/dev/null 2>&1; then echo "ok    $1"; else echo "FAIL  $1"; fail=1; fi; }
chk "verify-ano-pg running"  "[ -n \"\$(docker ps -q -f name=^verify-ano-pg\$)\" ]"
chk "verify-ano-app running" "[ -n \"\$(docker ps -q -f name=^verify-ano-app\$)\" ]"
chk "/health is 200"         "[ \"\$(curl -s -o /dev/null -w %{http_code} http://127.0.0.1:18090/health)\" = 200 ]"
chk "database reachable"     "docker exec verify-ano-pg psql -U postgres -d anoverify -Atc 'select 1'"
repo=$(docker inspect -f '{{index .Config.Labels "ano.verify.repo"}}' verify-ano-app 2>/dev/null)
echo "code under test: ${repo:-unknown}"
[ -n "$repo" ] && git -C "$repo" log -1 --format='commit %h %s' 2>/dev/null
echo "tables: $(docker exec verify-ano-pg psql -U postgres -d anoverify -Atc "select count(*) from information_schema.tables where table_schema='public'" 2>/dev/null)"
exit $fail
