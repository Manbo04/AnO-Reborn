#!/usr/bin/env python3
"""Drive the verify-ano instance over HTTP like a player (stdlib only). Usage: drive.py [all|front-door|nation-pages]
Writes evidence to $ANO_VERIFY_EVIDENCE/<UTC stamp>/ (default ~/ano-verify-evidence)."""
import http.cookiejar, json, os, random, re, string, subprocess, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone

BASE = "http://127.0.0.1:18090"
STAMP = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
EV = os.path.join(os.path.expanduser(os.environ.get("ANO_VERIFY_EVIDENCE", "~/ano-verify-evidence")), STAMP)
os.makedirs(EV, exist_ok=True)
PLAYER = "verify" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
PASSWORD = "Verify-pass-12345"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirect)
fails = []


def step(name, method, path, data=None, expect=None, contains=(), absent=("Traceback", "Internal Server Error")):
    """One real request. Records it. expect = acceptable status codes."""
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    t0 = time.time()
    try:
        r = opener.open(urllib.request.Request(BASE + path, data=body, method=method), timeout=60)
        status, text, loc = r.status, r.read().decode("utf-8", "replace"), r.headers.get("Location")
    except urllib.error.HTTPError as e:
        status, text, loc = e.code, e.read().decode("utf-8", "replace"), e.headers.get("Location")
    checks = {"status_ok": status in (expect or (200,))}
    for c in contains:
        checks["has:" + c] = c in text
    for a in absent:
        checks["lacks:" + a] = a not in text
    ok = all(checks.values())
    rec = {"step": name, "method": method, "path": re.sub(PLAYER, "PLAYER", path), "status": status,
           "location": loc, "checks": checks, "ok": ok, "ms": int((time.time() - t0) * 1000), "player": PLAYER}
    with open(os.path.join(EV, "steps.jsonl"), "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(("ok   " if ok else "FAIL ") + name, status, [k for k, v in checks.items() if not v] or "")
    if not ok:
        fails.append(name)
    return text


def follow(name, path, contains=(), hops=3):
    """GET a path and follow same-site redirects like a browser, recording every hop. Returns the final body."""
    for i in range(hops + 1):
        n = len(open(os.path.join(EV, "steps.jsonl")).read().splitlines()) if os.path.exists(os.path.join(EV, "steps.jsonl")) else 0
        body = step(f"{name} (hop {i})", "GET", path, expect=(200, 302), contains=contains if False else ())
        last = json.loads(open(os.path.join(EV, "steps.jsonl")).read().splitlines()[-1])
        if last["status"] != 302 or not (last["location"] or "").startswith("/"):
            break
        path = last["location"]
    final_ok = last["status"] == 200 and all(c in body for c in contains)
    with open(os.path.join(EV, "steps.jsonl"), "a") as f:
        f.write(json.dumps({"step": name + " final", "ok": final_ok, "final_path": re.sub(PLAYER, "PLAYER", path), "contains": list(contains)}) + "\n")
    print(("ok   " if final_ok else "FAIL ") + name + " final", path)
    if not final_ok:
        fails.append(name)
    return body


def csrf(text):
    m = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', text)
    assert m, "no csrf_token on the page"
    return m.group(1)


def sql(q):
    return subprocess.run(["docker", "exec", "verify-ano-pg", "psql", "-U", "postgres", "-d", "anoverify", "-Atc", q],
                          capture_output=True, text=True, check=True).stdout.strip()


def snapshot(fname):
    q = ("select 'users',count(*) from users union all select 'stats',count(*) from stats "
         "union all select 'provinces',count(*) from provinces union all select 'login_events',count(*) from login_events")
    out = sql(q)
    uid = sql(f"select id from users where username='{PLAYER}'")
    if uid:
        out += "\nplayer " + sql(f"select id,username,auth_type from users where id={uid}")
        out += "\nplayer_provinces " + sql(f"select count(*) from provinces where userid={uid}")
        out += "\nplayer_stats " + sql(f"select count(*) from stats where id={uid}")
    open(os.path.join(EV, fname), "w").write(out + "\n")
    return out


def front_door():
    page = step("signup page", "GET", "/signup/", contains=('name="csrf_token"', 'name="username"'))
    step("signup submit (real form)", "POST", "/register/email", expect=(302,), data=dict(
        csrf_token=csrf(page), continent="1", username=PLAYER, email=PLAYER + "@example.test", password=PASSWORD,
        confirmation=PASSWORD, terms_agree="1", leader_name="Verifier", capital_name="Provera", ruling_party="QA", currency_name="Cr"))
    follow("new player lands on nation page", "/country?briefing=start", contains=(PLAYER,))
    jar.clear()  # a real player logs out / returns later: prove the login form works too
    page = step("login page", "GET", "/login/", contains=('name="csrf_token"',))
    step("login submit", "POST", "/login/", expect=(302,), data=dict(csrf_token=csrf(page), username=PLAYER, password=PASSWORD))
    follow("nation page after login", "/country", contains=(PLAYER,))
    n = sql(f"select (select count(*) from users where username='{PLAYER}'),(select count(*) from provinces p join users u on u.id=p.userid where u.username='{PLAYER}'),(select count(*) from stats s join users u on u.id=s.id where u.username='{PLAYER}')")
    ok = n.split("|") == ["1", "1", "1"]
    open(os.path.join(EV, "steps.jsonl"), "a").write(json.dumps({"step": "db side effects: 1 user, 1 province, 1 stats row", "ok": ok, "rows": n}) + "\n")
    print(("ok   " if ok else "FAIL ") + "db side effects (user|province|stats)", n)
    if not ok:
        fails.append("db side effects")


PAGES = ["/my_country", "/provinces", "/market", "/marketoffer/", "/mechanics", "/mechanics/revenue", "/mechanics/resources",
         "/mechanics/war", "/countries", "/coalitions", "/wars", "/military", "/account", "/statistics", "/rankings"]


def nation_pages():
    for p in PAGES:
        follow("page " + p, p)


FEATURES = {"front-door": front_door, "nation-pages": nation_pages}

if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    snapshot("db-before.txt")
    todo = list(FEATURES) if which == "all" else [which]
    if "nation-pages" in todo and "front-door" not in todo:
        todo.insert(0, "front-door")  # pages need a logged-in player
    for name in todo:
        print("== " + name)
        FEATURES[name]()
    snapshot("db-after.txt")
    open(os.path.join(EV, "commit.txt"), "w").write(subprocess.run(
        ["bash", "-c", "docker inspect -f '{{index .Config.Labels \"ano.verify.repo\"}}' verify-ano-app | xargs -I{} git -C {} log -1 --format='%H %s'"],
        capture_output=True, text=True).stdout)
    open(os.path.join(EV, "app.log"), "w").write(subprocess.run(["docker", "logs", "verify-ano-app"], capture_output=True, text=True).stdout[-20000:])
    print("evidence:", EV)
    sys.exit(1 if fails else 0)
