from flask import Blueprint, render_template, request, redirect, session, send_from_directory, flash, Response, current_app, jsonify
from xml.sax.saxutils import escape
from helpers import login_required, error
from database import get_request_cursor
import os
import time as time_module
import json

bp = Blueprint('main_bp', __name__)

@bp.route("/", methods=["GET", "POST"])
def index():
    from flask import make_response

    if session.get("user_id"):
        return make_response(render_template("hub.html", **_hub_context()))

    # The landing page's slide-in login drawer posts to /login, which verifies
    # reCAPTCHA when RECAPTCHA_SECRET_KEY is set -- render the widget here too.
    resp = make_response(
        render_template(
            "index.html", recaptcha_site_key=os.getenv("RECAPTCHA_SITE_KEY", "")
        )
    )
    return resp


def _hub_context():
    from app_core.chat import repositories as chat_repo

    user_id = session["user_id"]
    with get_request_cursor() as db:
        db.execute("SELECT username FROM users WHERE id=%s", (user_id,))
        row = db.fetchone()
        username = row[0] if row else None
        chat_history = chat_repo.list_global_chat_messages()

    online_sender_ids = []
    for m in chat_history:
        sid = m["sender_id"]
        if sid not in online_sender_ids:
            online_sender_ids.append(sid)
        if len(online_sender_ids) >= 4:
            break

    return dict(
        username=username,
        chat_history=chat_history,
        online_sender_ids=online_sender_ids,
        **_hub_global_stats(),
    )


_HUB_GLOBAL_TTL_SECONDS = 30


def _hub_global_stats():
    """Hub numbers/news/threads identical for every viewer, cached 30s.

    These were ~11 queries on every home-page view for every player; none of
    them are per-user, and 30s of staleness is invisible on "nations online"
    style counters.
    """
    from database import query_cache

    cached = query_cache.get("hub_global_stats")
    if cached is not None:
        return cached
    stats = _build_hub_global_stats()
    query_cache.set("hub_global_stats", stats, ttl_seconds=_HUB_GLOBAL_TTL_SECONDS)
    return stats


def _build_hub_global_stats():
    from app_core.community import repositories as community_repo

    with get_request_cursor() as db:
        db.execute(
            "SELECT COUNT(*) FROM users WHERE last_active > now() - interval '5 minutes'"
        )
        nations_online = db.fetchone()[0]

        db.execute("SELECT COUNT(*) FROM users u WHERE u.auth_type IS DISTINCT FROM 'bot' AND NOT COALESCE(u.hidden_from_rankings, FALSE)")
        total_nations = db.fetchone()[0]

        db.execute("SELECT COUNT(*) FROM wars WHERE peace_date IS NULL")
        wars_now = db.fetchone()[0]

        db.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT created_at FROM coalition_messages WHERE created_at > now() - interval '24 hours'
                UNION ALL
                SELECT created_at FROM direct_messages WHERE created_at > now() - interval '24 hours'
                UNION ALL
                SELECT created_at FROM global_chat_messages WHERE created_at > now() - interval '24 hours'
            ) recent_messages
            """
        )
        messages_today = db.fetchone()[0]

        # Each item carries a real flag image (the relevant nation's, via
        # /flag/country/<id>) instead of the reference mockup's invented
        # stock photos -- there's no per-story photo in this game, but a
        # real flag is a genuine, always-available image, not a placeholder.
        news = []
        db.execute("SELECT id, username FROM users ORDER BY id DESC LIMIT 3")
        for uid, name in db.fetchall():
            news.append({
                "flag_user_id": uid,
                "title": f"New nation: {name}",
                "snippet": "A new nation has risen to power in Terra.",
                "href": f"/country/id={uid}",
            })

        db.execute(
            """
            SELECT wars.id, u1.id, u1.username, u2.username
            FROM wars
            JOIN users u1 ON wars.attacker = u1.id
            JOIN users u2 ON wars.defender = u2.id
            WHERE wars.peace_date IS NULL
            ORDER BY wars.id DESC LIMIT 3
            """
        )
        for war_id, attacker_id, att, defn in db.fetchall():
            news.append({
                "flag_user_id": attacker_id,
                "title": f"{att} declared war on {defn}",
                "snippet": "A new conflict has begun.",
                "href": f"/war/{war_id}",
            })

        db.execute(
            """
            SELECT u.id, u.username, td.name
            FROM user_tech ut
            JOIN tech_dictionary td ON ut.tech_id = td.tech_id
            JOIN users u ON ut.user_id = u.id
            ORDER BY ut.user_id DESC LIMIT 3
            """
        )
        for uid, name, tech in db.fetchall():
            tech_name = str(tech).replace("_", " ").title()
            news.append({
                "flag_user_id": uid,
                "title": f"{name} researched {tech_name}",
                "snippet": "A new technology has been unlocked.",
                "href": f"/country/id={uid}",
            })


    return dict(
        nations_online=nations_online,
        total_nations=total_nations,
        wars_now=wars_now,
        messages_today=messages_today,
        news=news,
        recent_threads=community_repo.list_threads(limit=4),
        recent_devlog=community_repo.list_devlog_entries(limit=3),
    )


@bp.route("/favicon.ico")
@bp.route("/apple-touch-icon.png")
def favicon_root():
    """Google and browsers probe these root paths regardless of <link> tags."""
    if request.path.startswith("/apple"):
        return send_from_directory("static/images", "apple-touch-icon.png")
    return send_from_directory("static", "favicon.ico")


@bp.route("/robots.txt")
def robots():
    return send_from_directory("static", "robots.txt")


@bp.route("/google7c77c4ff4f7be650.html")
def google_search_console_verify():
    return send_from_directory("static", "google7c77c4ff4f7be650.html")


@bp.route("/sitemap.xml")
def sitemap():
    """Public pages Google uses for sitelinks and rich results."""
    site = "https://affairsandorder.org"
    pages = [
        ("/", "daily", "1.0"),
        ("/signup", "monthly", "0.9"),
        ("/login", "monthly", "0.9"),
        ("/tutorial", "weekly", "0.8"),
        ("/mechanics", "weekly", "0.8"),
        ("/mechanics/resources", "monthly", "0.6"),
        ("/mechanics/biomes", "monthly", "0.6"),
        ("/mechanics/revenue", "monthly", "0.6"),
        ("/mechanics/consumer_goods", "monthly", "0.6"),
        ("/mechanics/rations", "monthly", "0.6"),
        ("/mechanics/war", "monthly", "0.6"),
        ("/privacy", "yearly", "0.3"),
        ("/terms", "yearly", "0.3"),
        ("/forgot_password", "yearly", "0.4"),
        ("/rankings", "daily", "0.7"),
        ("/countries", "daily", "0.7"),
    ]
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for path, changefreq, priority in pages:
        loc = escape(f"{site}{path}")
        lines.append("  <url>")
        lines.append(f"    <loc>{loc}</loc>")
        lines.append(f"    <changefreq>{changefreq}</changefreq>")
        lines.append(f"    <priority>{priority}</priority>")
        lines.append("  </url>")
    lines.append("</urlset>")
    body = "\n".join(lines)
    return Response(body, mimetype="application/xml")

_TUTORIAL_CHAPTERS_CACHE: list | None = None


def _load_tutorial_chapters() -> list:
    """Chapter metadata for tutorial.html (video stems, posters, follow links).

    tutorial.html indexes tutorial_chapters[0..9], so this always returns a
    10-entry list — padded with inert placeholders if chapters.json is short
    or unreadable — so the page can never 500 on missing metadata.
    """
    global _TUTORIAL_CHAPTERS_CACHE
    if _TUTORIAL_CHAPTERS_CACHE is None:
        import json
        import os

        from flask import current_app

        chapters: list = []
        try:
            path = os.path.join(
                current_app.static_folder, "tutorial", "chapters.json"
            )
            with open(path, encoding="utf-8") as f:
                chapters = json.load(f).get("chapters", []) or []
        except Exception:
            chapters = []
        while len(chapters) < 10:
            chapters.append(
                {
                    "stem": "ch00-missing",
                    "title": "Tutorial chapter",
                    "poster": "images/province.jpg",
                    "aria_label": "Tutorial chapter",
                    "follow_links": [],
                }
            )
        _TUTORIAL_CHAPTERS_CACHE = chapters
    return _TUTORIAL_CHAPTERS_CACHE


@bp.route("/war-board")
def war_board():
    # Playable prototype of the proposed hex-board war system (community vote).
    return send_from_directory(os.path.join(current_app.static_folder, "war-board"), "index.html")


@bp.route("/tutorial", methods=["GET"])
def tutorial():
    # Logged-in players get the hands-on Command Briefing (in-game guided tour,
    # app_core/tutorial/tour.py) instead of the old read-and-quiz course, which
    # stays as a public guide for visitors and search engines.
    if session.get("user_id"):
        from app_core.tutorial.tour import is_tour_eligible

        try:
            with get_request_cursor() as db:
                eligible = is_tour_eligible(db, session["user_id"])
        except Exception:
            eligible = False
        if eligible:
            session["tour_active"] = True
            return redirect("/country?briefing=start")
        # Established nations keep the old written guide.
        session.pop("tour_active", None)
    # Values mirror static/tutorial.js fallbacks; the quiz answers reference
    # them, so keep the two places in sync if game balance changes.
    tutorial_constants = {
        "tax_per_citizen": 0.75,
    }
    return render_template(
        "tutorial.html",
        tutorial_chapters=_load_tutorial_chapters(),
        tutorial_constants=tutorial_constants,
    )

@bp.route("/mechanics", methods=["GET"])
def mechanics():
    import variables
    return render_template(
        "mechanics.html",
        school_capacity={
            "primary": variables.PRIMARY_SCHOOL_CAPACITY,
            "high_school": variables.HIGH_SCHOOL_CAPACITY,
            "university": variables.UNIVERSITY_CAPACITY,
        },
    )

@bp.route("/privacy", methods=["GET"])
def privacy_policy(): return render_template("privacy_policy.html")

@bp.route("/terms", methods=["GET"])
def terms_of_service(): return render_template("terms_of_service.html")

@bp.route("/dns_troubleshoot", methods=["GET"])
def dns_troubleshoot(): return render_template("dns_troubleshoot.html")

@bp.route("/mechanics/consumer_goods", methods=["GET"])
def mechanics_consumer_goods(): return render_template("mechanics/consumer_goods.html")

@bp.route("/mechanics/revenue", methods=["GET"])
def mechanics_revenue(): return render_template("mechanics/revenue.html")

@bp.route("/mechanics/resources", methods=["GET"])
def mechanics_resources(): return render_template("mechanics/resources.html")

@bp.route("/mechanics/rations", methods=["GET"])
def mechanics_rations(): return render_template("mechanics/rations.html")

@bp.route("/mechanics/war", methods=["GET"])
def mechanics_war(): return render_template("mechanics/war.html")

@bp.route("/mechanics/biomes", methods=["GET"])
def mechanics_biomes():
    import game_ui
    from app_core.economy.biome_buildings import (
        ALL_MINE_BUILDINGS,
        MINE_INFO,
        mines_for_biome,
    )

    def mine_badge(mine_name):
        return {
            "name": mine_name,
            "display_name": MINE_INFO[mine_name]["display_name"],
            "resource": MINE_INFO[mine_name]["resource"],
            "icon": game_ui.BUILDING_VISUAL_ICONS.get(mine_name, "domain"),
        }

    biomes = []
    for biome in game_ui.nation_biome_choices():
        allowed = mines_for_biome(biome["value"])
        biomes.append({**biome, "mines": [mine_badge(m) for m in allowed]})

    all_mines = [mine_badge(m) for m in ALL_MINE_BUILDINGS]
    matrix = [
        {
            "biome": biome["label"],
            "allowed": set(mines_for_biome(biome["value"])),
        }
        for biome in game_ui.nation_biome_choices()
    ]

    return render_template(
        "mechanics/biomes.html",
        biomes=biomes,
        all_mines=all_mines,
        matrix=matrix,
    )

_FLAG_MAX_PX = 300
_FLAG_SHRINK_OVER_BYTES = 40_000


def _shrink_flag_bytes(data, mimetype):
    """Downscale oversized legacy flag images (some are raw 4288x2844, 1.4MB).

    Uploads already go through helpers.compress_flag_image (300px); this only
    catches old rows/files so every viewer stops downloading megabytes per flag.
    Falls back to the original bytes on any failure.
    """
    if len(data) <= _FLAG_SHRINK_OVER_BYTES or mimetype == "image/gif":
        return data, mimetype
    try:
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        if img.width <= _FLAG_MAX_PX and img.height <= _FLAG_MAX_PX:
            return data, mimetype
        img.thumbnail((_FLAG_MAX_PX, _FLAG_MAX_PX), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        if mimetype == "image/png" and img.mode in ("RGBA", "LA", "P"):
            img.save(out, "PNG", optimize=True)
            return out.getvalue(), "image/png"
        img.convert("RGB").save(out, "JPEG", quality=85, optimize=True)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return data, mimetype


def _serve_flag_file(cache_key, fname):
    """static/flags file fallback, resized + cached like DB-stored flags."""
    path = os.path.join(current_app.static_folder, "flags", fname)
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception:
        return send_from_directory("static/flags", fname)
    low = fname.lower()
    mimetype = "image/png" if low.endswith(".png") else "image/gif" if low.endswith(".gif") else "image/jpeg"
    body, mimetype = _shrink_flag_bytes(raw, mimetype)
    if len(serve_flag._cache) < 500:
        serve_flag._cache[cache_key] = (body, mimetype, time_module.time())
    response = Response(body, mimetype=mimetype)
    response.headers["Cache-Control"] = "public, max-age=30, must-revalidate"
    return response


@bp.route("/flag/<flag_type>/<int:flag_id>")
def serve_flag(flag_type, flag_id):
    import base64
    from database import table_has_column

    cache_key = f"{flag_type}_{flag_id}"
    if not hasattr(serve_flag, "_cache"): serve_flag._cache = {}
    cached = serve_flag._cache.get(cache_key)
    if cached is not None:
        body, mimetype, cached_at = cached
        if time_module.time() - cached_at < 300:
            response = Response(body, mimetype=mimetype)
            response.headers["Cache-Control"] = "public, max-age=30, must-revalidate"
            return response
        else: del serve_flag._cache[cache_key]

    with get_request_cursor() as cur:
        row = None
        try:
            if flag_type == "country":
                if table_has_column("users", "flag_data"):
                    cur.execute("SELECT flag_data FROM users WHERE id = %s", (flag_id,))
                    row = cur.fetchone()
                if not (row and row[0]):
                    cur.execute("SELECT flag FROM users WHERE id = %s", (flag_id,))
                    fname = cur.fetchone()
                    if fname and fname[0]: return _serve_flag_file(cache_key, fname[0])
            elif flag_type == "coalition":
                if table_has_column("colnames", "flag_data"):
                    cur.execute("SELECT flag_data FROM colNames WHERE id = %s", (flag_id,))
                    row = cur.fetchone()
                if not (row and row[0]):
                    cur.execute("SELECT flag FROM colNames WHERE id = %s", (flag_id,))
                    fname = cur.fetchone()
                    if fname and fname[0]: return _serve_flag_file(cache_key, fname[0])
            elif flag_type == "province":
                # No filesystem fallback for provinces -- flag_data (DB) is
                # the only storage, added in migration 0073.
                cur.execute("SELECT flag_data FROM provinces WHERE id = %s", (flag_id,))
                row = cur.fetchone()
                if not (row and row[0]):
                    return send_from_directory("static/flags", "default_flag.jpg")
            else: return send_from_directory("static/flags", "default_flag.jpg")
        except Exception:
            cur.connection.rollback()
            return send_from_directory("static/flags", "default_flag.jpg")

        if row and row[0]:
            try:
                flag_data = base64.b64decode(row[0])
                if flag_data[:8] == b"\x89PNG\r\n\x1a\n": mimetype = "image/png"
                elif flag_data[:2] == b"\xff\xd8": mimetype = "image/jpeg"
                elif flag_data[:6] in (b"GIF87a", b"GIF89a"): mimetype = "image/gif"
                else: mimetype = "image/png"

                flag_data, mimetype = _shrink_flag_bytes(flag_data, mimetype)
                if len(serve_flag._cache) < 500: serve_flag._cache[cache_key] = (flag_data, mimetype, time_module.time())
                response = Response(flag_data, mimetype=mimetype)
                response.headers["Cache-Control"] = "public, max-age=30, must-revalidate"
                return response
            except Exception as e: pass

        if flag_type == "country": cur.execute("SELECT flag FROM users WHERE id = %s", (flag_id,))
        else: cur.execute("SELECT flag FROM colNames WHERE id = %s", (flag_id,))
        row = cur.fetchone()
        if row and row[0]:
            try: return _serve_flag_file(cache_key, row[0])
            except Exception: pass

        default_path = os.path.join(current_app.static_folder, "flags", "default_flag.jpg")
        try:
            with open(default_path, "rb") as f: default_bytes = f.read()
            if len(serve_flag._cache) < 500: serve_flag._cache[cache_key] = (default_bytes, "image/jpeg", time_module.time())
        except Exception: pass
        return send_from_directory("static/flags", "default_flag.jpg")


@bp.route("/api/quick_search")
@login_required
def api_quick_search():
    """Instant nation+coalition search for the redesigned UI's topbar dropdown
    (see /Users/dede/ano-redesign/plan/PRODUCTION_PORT_PLAN.md §6.1). Distinct
    from /countries' and /coalitions' own full server-side search+pagination —
    this is a small, cheap, capped lookup for a type-ahead box, not a results
    page. Reuses the existing /flag/<type>/<id> route for flag images rather
    than doing an expensive per-row flag lookup here.
    """
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"nations": [], "coalitions": []})

    like = f"%{q}%"
    nations = []
    coalitions = []
    with get_request_cursor(read_only=True) as cur:
        try:
            if q.isdigit():
                cur.execute(
                    "SELECT id, username FROM users WHERE id = %s LIMIT 5",
                    (int(q),),
                )
            else:
                cur.execute(
                    "SELECT id, username FROM users WHERE username ILIKE %s ORDER BY username LIMIT 5",
                    (like,),
                )
            nations = [{"id": r[0], "name": r[1], "flag_url": f"/flag/country/{r[0]}"} for r in cur.fetchall()]
        except Exception:
            cur.connection.rollback()
            nations = []

        try:
            if q.isdigit():
                cur.execute(
                    "SELECT id, name FROM colNames WHERE id = %s LIMIT 5",
                    (int(q),),
                )
            else:
                cur.execute(
                    "SELECT id, name FROM colNames WHERE name ILIKE %s ORDER BY name LIMIT 5",
                    (like,),
                )
            coalitions = [{"id": r[0], "name": r[1], "flag_url": f"/flag/coalition/{r[0]}"} for r in cur.fetchall()]
        except Exception:
            cur.connection.rollback()
            coalitions = []

    return jsonify({"nations": nations, "coalitions": coalitions})


@bp.route("/api/problems")
@login_required
def api_problems():
    """Items for the red problems bar; empty while its flag is off."""
    from app_core import problems_bar

    user_id = session["user_id"]
    if not problems_bar.enabled(user_id):
        return jsonify({"items": []})
    return jsonify({"items": problems_bar.nation_problems(user_id)})


@bp.route("/api/notifications")
@login_required
def api_notifications():
    """Real personal notifications for the redesigned UI's topbar bell (see
    /Users/dede/ano-redesign/plan/PRODUCTION_PORT_PLAN.md §6.1). Reads the
    same 'news' table country.html's own Reports & News section already
    reads/dismisses from (news.destination_id) -- this is just a second,
    lightweight view onto the same real data, not a new notification system.
    """
    from datetime import date as _date

    user_id = session["user_id"]
    items = []
    with get_request_cursor(read_only=True) as cur:
        try:
            try:
                cur.execute(
                    "SELECT id, message, date, COALESCE(is_read, FALSE) FROM news WHERE destination_id=%s ORDER BY id DESC LIMIT 6",
                    (user_id,),
                )
                rows = cur.fetchall()
            except Exception:
                cur.connection.rollback()
                cur.execute(
                    "SELECT id, message, date FROM news WHERE destination_id=%s ORDER BY id DESC LIMIT 6",
                    (user_id,),
                )
                rows = [(*r, False) for r in cur.fetchall()]

            today = _date.today()
            for r in rows:
                row_id = r[0]
                message = r[1]
                day = r[2]
                is_read = r[3] if len(r) > 3 else False
                if day is None:
                    when = ""
                else:
                    days_old = (today - day).days
                    when = "Today" if days_old <= 0 else ("Yesterday" if days_old == 1 else f"{days_old}d ago")
                items.append({"id": row_id, "message": message, "when": when, "is_read": bool(is_read)})
        except Exception:
            try:
                cur.connection.rollback()
            except Exception:
                pass
            items = []

    return jsonify({"items": items})


@bp.route("/api/news/mark_read", methods=["POST"])
@login_required
def api_news_mark_read():
    """Mark all unread news for the current user as seen/read."""
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"success": False, "error": "Unauthorized"}), 401

    try:
        with get_request_cursor() as cur:
            try:
                cur.execute(
                    "UPDATE news SET is_read = TRUE WHERE destination_id = %s AND (is_read IS FALSE OR is_read IS NULL)",
                    (user_id,),
                )
            except Exception:
                cur.connection.rollback()

        try:
            from database import query_cache
            query_cache.delete(f"notif_count_{user_id}")
        except Exception:
            pass

        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@bp.route("/api/news/clear_all", methods=["POST"])
@login_required
def api_news_clear_all():
    """Clear entire news history for the current user."""
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"success": False, "error": "Unauthorized"}), 401

    try:
        with get_request_cursor() as cur:
            cur.execute("DELETE FROM news WHERE destination_id = %s", (user_id,))

        try:
            from database import query_cache
            query_cache.delete(f"notif_count_{user_id}")
        except Exception:
            pass

        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500
