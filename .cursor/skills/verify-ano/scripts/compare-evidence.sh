#!/usr/bin/env bash
# usage: compare-evidence.sh <evidenceDirA> <evidenceDirB>  -- same behavior? (ignores timing and random player names)
norm() { python3 - "$1" <<'PY'
import json, sys, re
for line in open(sys.argv[1] + "/steps.jsonl"):
    d = json.loads(line)
    d = {k: v for k, v in d.items() if k not in ("ms", "player", "t")}
    print(re.sub(r"verify[a-z0-9]{8}", "PLAYER", json.dumps(d, sort_keys=True)))
PY
}
diff <(norm "$1") <(norm "$2") && diff <(sed -E 's/verify[a-z0-9]{8}/PLAYER/g; s/[0-9]{4}-[0-9-]+ [0-9:.]+//g' "$1/db-after.txt") <(sed -E 's/verify[a-z0-9]{8}/PLAYER/g; s/[0-9]{4}-[0-9-]+ [0-9:.]+//g' "$2/db-after.txt") && echo "SAME BEHAVIOR"
