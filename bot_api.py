"""Authenticated HTTP API for the AnO Discord bot (internal use only)."""


import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint, jsonify, request

logger = logging.getLogger(__name__)

from database import (
    UserQueries,
    assign_discord_id_to_user,
    discord_link_codes_table_exists,
    get_coalition_members_table,
    get_user_full_data,
    resolve_user_id_by_discord,
    users_table_has_column,
    QueryHelper,
)
from helpers import get_influence

bp = Blueprint("bot_api", __name__)

CODE_TTL_MINUTES = int(os.getenv("DISCORD_LINK_CODE_TTL_MINUTES", "30"))
CODE_LENGTH = 8
SNAPSHOT_CACHE_TTL_SECONDS = int(os.getenv("BOT_NATION_SNAPSHOT_CACHE_SECONDS", "90"))
_snapshot_cache: Dict[int, Tuple[float, Dict[str, Any]]] = {}


def _bot_secret() -> Optional[str]:
    explicit = (os.getenv("BOT_API_SECRET") or "").strip()
    if explicit:
        return explicit
    if os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("ENVIRONMENT") == "PROD":
        return None
    secret_key = (os.getenv("SECRET_KEY") or "").strip()
    if secret_key:
        return hashlib.sha256(f"ano-bot-api-v1:{secret_key}".encode()).hexdigest()
    return None


def _require_bot_secret() -> Optional[Tuple[Any, int]]:
  secret = _bot_secret()
  if not secret:
    return jsonify({"error": "Bot API not configured"}), 503
  header = request.headers.get("X-Bot-Secret") or ""
  if not hmac.compare_digest(header, secret):
    return jsonify({"error": "Forbidden"}), 403
  return None


def _discord_user_id_from_request() -> Optional[str]:
  return (request.headers.get("X-Discord-User-Id") or "").strip() or None


def _resolve_nation_identifier(identifier: str) -> Optional[str]:
  if not identifier or not str(identifier).strip():
    return None
  raw = str(identifier).strip()
  if raw.isdigit():
    row = QueryHelper.fetch_one(
      "SELECT id FROM users WHERE id::text = %s", (raw,)
    )
    if row:
        return str(row[0])
  row = QueryHelper.fetch_one(
      "SELECT id FROM users WHERE LOWER(username) = LOWER(%s) LIMIT 1",
      (raw,),
  )
  return str(row[0]) if row else None


_wars_schema_cache: Optional[Dict[str, Optional[str]]] = None


def _wars_schema() -> Dict[str, Optional[str]]:
    """Detect wars table column names (legacy id/attacker/defender vs normalized)."""
    global _wars_schema_cache
    if _wars_schema_cache is not None:
        return _wars_schema_cache
    cols: set = set()
    try:
        rows = QueryHelper.fetch_all(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'wars'
            """
        )
        cols = {(r[0] or "").lower() for r in rows or []}
    except Exception as exc:
        logger.warning("wars schema detection failed: %s", exc)
    _wars_schema_cache = {
        "war_pk": "war_id" if "war_id" in cols else "id" if "id" in cols else None,
        "attacker": (
            "attacker_id"
            if "attacker_id" in cols
            else "attacker"
            if "attacker" in cols
            else None
        ),
        "defender": (
            "defender_id"
            if "defender_id" in cols
            else "defender"
            if "defender" in cols
            else None
        ),
    }
    return _wars_schema_cache


def _empty_coalition() -> Dict[str, Any]:
    return {
        "coalition_id": None,
        "coalition_name": None,
        "role": None,
        "tax_rate": 0,
    }


def _coalition_from_row(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not row:
        return _empty_coalition()
    return {
        "coalition_id": row.get("colid"),
        "coalition_name": row.get("name"),
        "role": row.get("role"),
        "tax_rate": int(row.get("tax_rate") or 0),
    }


def _coalition_summary(user_id: int, db=None) -> Dict[str, Any]:
    members_tbl = get_coalition_members_table()
    if not members_tbl:
        return _empty_coalition()
    query = f"""
        SELECT cm.colid, cm.role, c.name, COALESCE(c.tax_rate, 0) AS tax_rate
        FROM {members_tbl} cm
        LEFT JOIN colNames c ON c.id = cm.colid
        WHERE cm.userid = %s
    """
    if db is not None:
        db.execute(query, (user_id,))
        row = db.fetchone()
        return _coalition_from_row(dict(row) if row else None)
    row = QueryHelper.fetch_one(query, (user_id,), dict_cursor=True)
    return _coalition_from_row(row)


def _active_war_count(user_id: int) -> int:
    schema = _wars_schema()
    atk, dfn = schema.get("attacker"), schema.get("defender")
    if not atk or not dfn:
        return 0
    row = QueryHelper.fetch_one(
        f"""
        SELECT COUNT(*) FROM wars
        WHERE peace_date IS NULL
          AND ({atk} = %s OR {dfn} = %s)
        """,
        (user_id, user_id),
    )
    return int(row[0]) if row else 0


def _rows_to_active_wars(user_id: int, rows: List[Any]) -> List[Dict[str, Any]]:
    wars: List[Dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        attacker_id = row["attacker_id"]
        defender_id = row["defender_id"]
        # ids can arrive as str or int depending on caller/column type.
        if str(user_id) == str(attacker_id):
            opponent_id = defender_id
            opponent_name = row["defender_name"]
            side = "attacker"
        else:
            opponent_id = attacker_id
            opponent_name = row["attacker_name"]
            side = "defender"
        wars.append(
            {
                "war_id": row["war_id"],
                "side": side,
                "war_type": row.get("war_type"),
                "opponent_id": opponent_id,
                "opponent_name": opponent_name,
            }
        )
    return wars


def _list_active_wars(user_id: int, db=None) -> List[Dict[str, Any]]:
    schema = _wars_schema()
    war_pk, atk, dfn = schema.get("war_pk"), schema.get("attacker"), schema.get("defender")
    if not war_pk or not atk or not dfn:
        return []
    query = f"""
        SELECT w.{war_pk} AS war_id, w.{atk} AS attacker_id, w.{dfn} AS defender_id,
               w.war_type,
               ua.username AS attacker_name, ud.username AS defender_name
        FROM wars w
        JOIN users ua ON ua.id = w.{atk}
        JOIN users ud ON ud.id = w.{dfn}
        WHERE w.peace_date IS NULL
          AND (w.{atk} = %s OR w.{dfn} = %s)
        ORDER BY w.{war_pk} DESC
        LIMIT 12
    """
    if db is not None:
        db.execute(query, (user_id, user_id))
        rows = [dict(r) for r in db.fetchall() or []]
        return _rows_to_active_wars(user_id, rows)
    rows = QueryHelper.fetch_all(query, (user_id, user_id), dict_cursor=True)
    return _rows_to_active_wars(user_id, rows or [])


def warmup_bot_api() -> None:
    """Preload schema detection so first slash command is not slow."""
    _wars_schema()


def _snapshot_cache_get(user_id: int) -> Optional[Dict[str, Any]]:
    entry = _snapshot_cache.get(user_id)
    if not entry:
        return None
    expires_at, data = entry
    if time.monotonic() > expires_at:
        _snapshot_cache.pop(user_id, None)
        return None
    return data


def _snapshot_cache_set(user_id: int, data: Dict[str, Any]) -> None:
    if len(_snapshot_cache) > 800:
        _snapshot_cache.clear()
    _snapshot_cache[user_id] = (
        time.monotonic() + SNAPSHOT_CACHE_TTL_SECONDS,
        data,
    )


def _fetch_nation_snapshot_combined(user_id: int) -> Dict[str, Any]:
    """One DB connection, few queries — avoids 10+ round trips for Discord."""
    from psycopg2.extras import RealDictCursor

    from database import get_db_cursor, users_table_has_column

    started = time.perf_counter()
    extra_user_cols: List[str] = []
    if users_table_has_column("join_number"):
        extra_user_cols.append("u.join_number")
    if users_table_has_column("last_active"):
        extra_user_cols.append("u.last_active")
    extra_sql = (", " + ", ".join(extra_user_cols)) if extra_user_cols else ""

    with get_db_cursor(cursor_factory=RealDictCursor) as db:
        db.execute(
            f"""
            SELECT u.id, u.username, u.date AS date_joined{extra_sql},
                   s.location, s.gold, s.manpower, s.default_defense,
                   prov.province_count, prov.total_population, prov.total_land,
                   prov.total_cities, prov.avg_happiness, prov.avg_productivity
            FROM users u
            LEFT JOIN stats s ON s.id = u.id
            LEFT JOIN (
                SELECT userid AS uid,
                       COUNT(id) AS province_count,
                       COALESCE(SUM(population), 0) AS total_population,
                       COALESCE(SUM(land), 0) AS total_land,
                       COALESCE(SUM(citycount), 0) AS total_cities,
                       COALESCE(AVG(happiness), 0) AS avg_happiness,
                       COALESCE(AVG(productivity), 0) AS avg_productivity
                FROM provinces
                WHERE userid = %s
                GROUP BY userid
            ) prov ON prov.uid = u.id
            WHERE u.id = %s
            """,
            (user_id, user_id),
        )
        base = db.fetchone()
        if not base:
            return {}

        db.execute(
            """
            SELECT rd.name, ue.quantity::bigint AS quantity
            FROM user_economy ue
            INNER JOIN resource_dictionary rd ON rd.resource_id = ue.resource_id
            WHERE ue.user_id = %s AND ue.quantity > 0 AND rd.is_active = TRUE
            ORDER BY ue.quantity DESC
            LIMIT 24
            """,
            (user_id,),
        )
        resources = {
            r["name"]: int(r["quantity"]) for r in db.fetchall() or []
        }

        db.execute(
            """
            SELECT ud.name, um.quantity::bigint AS quantity
            FROM user_military um
            INNER JOIN unit_dictionary ud ON ud.unit_id = um.unit_id
            WHERE um.user_id = %s AND um.quantity > 0 AND ud.is_active = TRUE
            """,
            (user_id,),
        )
        military = {r["name"]: int(r["quantity"]) for r in db.fetchall() or []}
        military["manpower"] = int(base.get("manpower") or 0)
        military["default_defense"] = base.get("default_defense") or ""

        coalition = _coalition_summary(user_id, db=db)
        wars = _list_active_wars(user_id, db=db)
        influence = int(get_influence(user_id, db=db) or 0)

    province_count = int(base.get("province_count") or 0)
    snap: Dict[str, Any] = {
        "id": base["id"],
        "username": base["username"],
        "location": base.get("location"),
        "gold": int(base.get("gold") or 0),
        "influence": influence,
        "coalition": coalition,
        "active_wars": len(wars),
        "active_wars_list": wars,
        "province_count": province_count,
        "provinces": {
            "province_count": province_count,
            "total_population": int(base.get("total_population") or 0),
            "total_land": int(base.get("total_land") or 0),
            "total_cities": int(base.get("total_cities") or 0),
            "avg_happiness": float(base.get("avg_happiness") or 0),
            "avg_productivity": float(base.get("avg_productivity") or 0),
        },
        "military": military,
        "resources": resources,
    }
    if base.get("date_joined"):
        snap["date_joined"] = str(base["date_joined"])
    if base.get("join_number") is not None:
        snap["join_number"] = int(base["join_number"])
    if base.get("last_active") is not None:
        la = base["last_active"]
        snap["last_active"] = (
            la.strftime("%Y-%m-%d %H:%M UTC")
            if hasattr(la, "strftime")
            else str(la)
        )

    elapsed = time.perf_counter() - started
    if elapsed > 2.0:
        logger.warning(
            "nation snapshot slow user_id=%s took %.2fs (combined path)",
            user_id,
            elapsed,
        )
    return snap


def _province_count(user_id: int) -> int:
    try:
        row = QueryHelper.fetch_one(
            """
            SELECT COUNT(id) AS province_count
            FROM provinces
            WHERE userid = %s
            """,
            (user_id,),
            dict_cursor=True,
        )
        if row and row.get("province_count") is not None:
            return int(row["province_count"])
    except Exception as exc:
        logger.warning("province count query failed for user %s: %s", user_id, exc)
    try:
        data = get_user_full_data(user_id)
        return int((data.get("provinces") or {}).get("province_count") or 0)
    except Exception:
        return 0


def _public_province_summary(user_id: int) -> Dict[str, Any]:
    """Province aggregates shown on the public country page."""
    try:
        row = QueryHelper.fetch_one(
            """
            SELECT COUNT(id) AS province_count,
                   COALESCE(SUM(population), 0) AS total_population,
                   COALESCE(SUM(land), 0) AS total_land,
                   COALESCE(SUM(citycount), 0) AS total_cities,
                   COALESCE(AVG(happiness), 0) AS avg_happiness,
                   COALESCE(AVG(productivity), 0) AS avg_productivity
            FROM provinces
            WHERE userid = %s
            """,
            (user_id,),
            dict_cursor=True,
        ) or {}
        return {
            "province_count": int(row.get("province_count") or 0),
            "total_population": int(row.get("total_population") or 0),
            "total_land": int(row.get("total_land") or 0),
            "total_cities": int(row.get("total_cities") or 0),
            "avg_happiness": float(row.get("avg_happiness") or 0),
            "avg_productivity": float(row.get("avg_productivity") or 0),
        }
    except Exception as exc:
        logger.warning("public province summary failed for user %s: %s", user_id, exc)
        return {"province_count": _province_count(user_id)}


def _user_account_meta(user_id: int) -> Dict[str, Any]:
    """Optional users columns for Discord display."""
    from database import users_table_has_column

    cols = ["date"]
    if users_table_has_column("join_number"):
        cols.append("join_number")
    if users_table_has_column("last_active"):
        cols.append("last_active")
    row = QueryHelper.fetch_one(
        f"SELECT {', '.join(cols)} FROM users WHERE id = %s",
        (user_id,),
        dict_cursor=True,
    )
    meta: Dict[str, Any] = {}
    if not row:
        return meta
    if row.get("date"):
        meta["date_joined"] = str(row["date"])
    if row.get("join_number") is not None:
        meta["join_number"] = int(row["join_number"])
    if row.get("last_active") is not None:
        la = row["last_active"]
        meta["last_active"] = (
            la.strftime("%Y-%m-%d %H:%M UTC")
            if hasattr(la, "strftime")
            else str(la)
        )
    return meta


def _enrich_nation_snapshot(snap: Dict[str, Any], user_id: int) -> None:
    """Add Locutus-style detail: provinces, military, resources (mutates snap)."""
    from database import ProvinceQueries

    try:
        prov = ProvinceQueries.get_user_provinces_summary(user_id)
        if prov:
            snap["provinces"] = {
                "province_count": int(prov.get("province_count") or snap.get("province_count") or 0),
                "total_population": int(prov.get("total_population") or 0),
                "total_land": int(prov.get("total_land") or 0),
                "total_cities": int(prov.get("total_cities") or 0),
                "avg_happiness": float(prov.get("avg_happiness") or 0),
                "avg_productivity": float(prov.get("avg_productivity") or 0),
            }
            snap["province_count"] = snap["provinces"]["province_count"]
    except Exception as exc:
        logger.warning("province summary failed for user %s: %s", user_id, exc)
        snap.setdefault("provinces", {})

    try:
        snap["military"] = UserQueries.get_user_military(user_id) or {}
    except Exception as exc:
        logger.warning("military snapshot failed for user %s: %s", user_id, exc)
        snap.setdefault("military", {})

    try:
        resources = UserQueries.get_user_resources(user_id)
        top = sorted(resources.items(), key=lambda x: x[1], reverse=True)
        snap["resources"] = {k: int(v) for k, v in top if int(v or 0) > 0}
    except Exception as exc:
        logger.warning("resources snapshot failed for user %s: %s", user_id, exc)
        snap.setdefault("resources", {})

    try:
        snap.update(_user_account_meta(user_id))
    except Exception as exc:
        logger.warning("user meta failed for user %s: %s", user_id, exc)


def _nation_snapshot(user_id: int, include_resources: bool = False) -> Dict[str, Any]:
    row = QueryHelper.fetch_one(
        "SELECT id, username FROM users WHERE id = %s",
        (user_id,),
        dict_cursor=True,
    )
    if not row:
        return {}

    # Public view: terrain only — treasury gold is owner-only (same as the
    # country page), so it is deliberately not selected here.
    stats_row = QueryHelper.fetch_one(
        "SELECT location FROM stats WHERE id = %s",
        (user_id,),
        dict_cursor=True,
    ) or {}

    try:
        influence = int(get_influence(user_id) or 0)
    except Exception as exc:
        logger.warning("get_influence failed for user %s: %s", user_id, exc)
        influence = 0

    try:
        coalition = _coalition_summary(user_id)
    except Exception as exc:
        logger.warning("coalition summary failed for user %s: %s", user_id, exc)
        coalition = {"coalition_id": None, "coalition_name": None, "role": None}

    try:
        active_wars = _active_war_count(user_id)
    except Exception as exc:
        logger.warning("active war count failed for user %s: %s", user_id, exc)
        active_wars = 0

    # Province aggregates are public on the country page (population,
    # cities, land), so the public view includes them too.
    provinces = _public_province_summary(user_id)

    snapshot: Dict[str, Any] = {
        "id": row["id"],
        "username": row["username"],
        "location": stats_row.get("location"),
        "influence": influence,
        "coalition": coalition,
        "active_wars": active_wars,
        "province_count": provinces.get("province_count", 0),
        "provinces": provinces,
        # Tells the embed to render treasury/military/commodities as
        # classified rather than as zeros.
        "public_view": True,
    }
    if include_resources:
        try:
            resources = UserQueries.get_user_resources(user_id)
            top = sorted(resources.items(), key=lambda x: x[1], reverse=True)[:12]
            snapshot["resources"] = {k: v for k, v in top if v > 0}
        except Exception as exc:
            logger.warning("resources snapshot failed for user %s: %s", user_id, exc)
            snapshot["resources"] = {}
    return snapshot


def nation_snapshot_for_bot(
    user_id: int,
    *,
    include_resources: bool = False,
    full_detail: bool = True,
) -> Dict[str, Any]:
    """Nation stats for Discord / API; never raises — returns partial data on errors."""
    try:
        if full_detail:
            cached = _snapshot_cache_get(user_id)
            if cached is not None:
                return cached
            snap = _fetch_nation_snapshot_combined(user_id)
            if snap:
                _snapshot_cache_set(user_id, snap)
            return snap

        snap = _nation_snapshot(
            user_id, include_resources=include_resources
        )
        if not snap:
            return {}
        try:
            snap["active_wars_list"] = _list_active_wars(user_id)
            snap["active_wars"] = len(snap["active_wars_list"])
        except Exception as exc:
            logger.warning("war list failed for user %s: %s", user_id, exc)
            snap["active_wars_list"] = []
        return snap
    except Exception as exc:
        logger.exception("nation_snapshot_for_bot failed for user %s: %s", user_id, exc)
        return {}


def create_discord_link_code(user_id: int) -> str:
  """Create a single-use link code for Discord /register."""
  if not discord_link_codes_table_exists():
    raise RuntimeError(
        "discord_link_codes table missing; run scripts/apply_discord_bot_migration.py"
    )
  code = secrets.token_hex(CODE_LENGTH // 2).upper()[:CODE_LENGTH]
  expires = datetime.now(timezone.utc) + timedelta(minutes=CODE_TTL_MINUTES)
  from database import get_db_cursor

  with get_db_cursor() as db:
    db.execute(
        "DELETE FROM discord_link_codes WHERE user_id = %s AND used_at IS NULL",
        (user_id,),
    )
    db.execute(
        """
        INSERT INTO discord_link_codes (code, user_id, expires_at)
        VALUES (%s, %s, %s)
        """,
        (code, user_id, expires),
    )
  return code


def get_active_discord_link_code(user_id: int) -> Optional[Dict[str, Any]]:
    """Return the newest unused, unexpired link code for this user, if any."""
    if not discord_link_codes_table_exists():
        return None
    from database import get_db_cursor

    with get_db_cursor() as db:
        db.execute(
            """
            SELECT code, expires_at
            FROM discord_link_codes
            WHERE user_id = %s
              AND used_at IS NULL
              AND expires_at > NOW()
            ORDER BY expires_at DESC
            LIMIT 1
            """,
            (user_id,),
        )
        row = db.fetchone()
    if not row:
        return None
    code, expires_at = row[0], row[1]
    return {"code": str(code), "expires_at": expires_at}


def register_discord_with_code(
    discord_user_id: str, code: str, discord_username: Optional[str] = None
) -> Tuple[bool, str, Optional[int]]:
  """Validate code and link Discord to nation. Returns (ok, message, user_id)."""
  if not discord_link_codes_table_exists():
    return False, "Discord bot registration is not available yet.", None
  if not users_table_has_column("discord_id"):
    return False, "Discord linking is not enabled on this server.", None

  code_norm = (code or "").strip().upper()
  if not code_norm:
    return False, "A link code is required.", None

  from database import get_db_cursor

  with get_db_cursor() as db:
    db.execute(
        """
        SELECT user_id, expires_at, used_at
        FROM discord_link_codes
        WHERE code = %s
        """,
        (code_norm,),
    )
    row = db.fetchone()
    if not row:
      return False, "Invalid or expired link code.", None
    user_id, expires_at, used_at = row[0], row[1], row[2]
    if used_at is not None:
      return False, "This link code was already used.", None
    now = datetime.now(timezone.utc)
    if expires_at.tzinfo is None:
      expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at < now:
      return False, "This link code has expired. Generate a new one on your account page.", None

    existing = resolve_user_id_by_discord(discord_user_id)
    if existing is not None and existing != user_id:
      return (
          False,
          "This Discord account is already linked to another nation.",
          None,
      )

    assign_discord_id_to_user(user_id, discord_user_id, discord_username=discord_username)
    db.execute(
        "UPDATE discord_link_codes SET used_at = NOW() WHERE code = %s",
        (code_norm,),
    )
  return True, "Nation linked successfully.", user_id


def is_coalition_leader(user_id: int) -> bool:
    """True when the nation is recorded as a leader in the coalition members table."""
    if not user_id:
        return False
    members_tbl = get_coalition_members_table()
    if not members_tbl:
        return False
    try:
        row = QueryHelper.fetch_one(
            f"SELECT 1 FROM {members_tbl} WHERE userid = %s AND role = 'leader' LIMIT 1",
            (user_id,),
        )
        return bool(row)
    except Exception as exc:
        logger.warning("is_coalition_leader(%s): %s", user_id, exc)
        return False


def _embed_to_dict(embed) -> Dict[str, Any]:
    data = embed.to_dict()
    color = data.get("color")
    if color is not None and color < 0:
        data["color"] = color & 0xFFFFFF
    return data


@bp.route("/api/bot/embed_version", methods=["GET"])
def bot_embed_version():
    """Public check that web deploy includes latest Discord embed UI."""
    from discord_bot.embeds import EMBED_UI_VERSION

    return jsonify(
        {
            "embed_ui": EMBED_UI_VERSION,
            "ok": True,
        }
    )


@bp.route("/api/bot/me_embed", methods=["GET"])
def bot_me_embed():
    err = _require_bot_secret()
    if err:
        return err
    from discord_bot.embeds import EMBED_UI_VERSION, build_nation_embed

    discord_user_id = _discord_user_id_from_request()
    if not discord_user_id:
        return jsonify({"error": "X-Discord-User-Id header required"}), 400
    user_id = resolve_user_id_by_discord(discord_user_id)
    if user_id is None:
        return jsonify(
            {"error": "Not registered. Link your nation with /register on Discord."}
        ), 404
    snap = nation_snapshot_for_bot(user_id)
    if not snap.get("id"):
        return jsonify({"error": "Could not load nation statistics."}), 500
    title = (request.args.get("title") or "Your nation").strip() or "Your nation"
    embed = build_nation_embed(snap, title)
    return jsonify({"embed": _embed_to_dict(embed), "embed_ui": EMBED_UI_VERSION})


@bp.route("/api/bot/nation_embed", methods=["GET"])
def bot_nation_embed():
    err = _require_bot_secret()
    if err:
        return err
    from discord_bot.embeds import EMBED_UI_VERSION, build_nation_embed

    identifier = request.args.get("identifier", "").strip()
    user_id = _resolve_nation_identifier(identifier)
    if user_id is None:
        return jsonify({"error": "Nation not found"}), 404

    # Check ownership — only the nation's own linked Discord user gets
    # full detail (exact gold/resources/military); everyone else gets a
    # summary view, same rule as /api/bot/nation and /api/bot/resources.
    # `trusted` is set only by staff-gated bot commands (e.g. /admin
    # nation, which requires Discord guild-admin permission) that need
    # guaranteed full detail regardless of ownership.
    is_owner = False
    discord_user_id = _discord_user_id_from_request()
    if discord_user_id:
        requester_id = resolve_user_id_by_discord(discord_user_id)
        if requester_id and str(requester_id) == str(user_id):
            is_owner = True
    trusted = request.args.get("trusted") == "1"

    snap = nation_snapshot_for_bot(user_id, full_detail=(is_owner or trusted))
    if not snap.get("id"):
        return jsonify({"error": "Could not load nation statistics."}), 500
    title = (request.args.get("title") or "Nation lookup").strip() or "Nation lookup"
    embed = build_nation_embed(snap, title)
    return jsonify({"embed": _embed_to_dict(embed), "embed_ui": EMBED_UI_VERSION})


@bp.route("/api/bot/health", methods=["GET"])
def bot_health():
    err = _require_bot_secret()
    if err:
        return err
    import subprocess

    sha = os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("GIT_COMMIT") or "unknown"
    try:
        sha = (
            subprocess.check_output(
                ["git", "rev-parse", "--short", "HEAD"],
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            .decode()
            .strip()
        )
    except Exception:
        pass
    return jsonify({"ok": True, "commit": sha, "discord_tables": discord_link_codes_table_exists()})


@bp.route("/api/bot/register", methods=["POST"])
def bot_register():
  err = _require_bot_secret()
  if err:
    return err
  payload = request.get_json(silent=True) or {}
  discord_user_id = str(payload.get("discord_user_id") or "").strip()
  discord_username = payload.get("discord_username") or payload.get("username")
  code = str(payload.get("code") or "").strip()
  if not discord_user_id:
    return jsonify({"error": "discord_user_id is required"}), 400
  ok, message, user_id = register_discord_with_code(
      discord_user_id, code, discord_username=discord_username
  )
  if not ok:
    return jsonify({"error": message}), 400
  username = None
  if user_id:
    urow = QueryHelper.fetch_one(
        "SELECT username FROM users WHERE id = %s",
        (user_id,),
        dict_cursor=True,
    )
    if urow:
      username = urow.get("username")
  is_leader = is_coalition_leader(user_id) if user_id else False
  return jsonify(
      {
          "ok": True,
          "message": message,
          "user_id": user_id,
          "username": username,
          "is_coalition_leader": is_leader,
      }
  )


@bp.route("/api/bot/me", methods=["GET"])
def bot_me():
  err = _require_bot_secret()
  if err:
    return err
  discord_user_id = _discord_user_id_from_request()
  if not discord_user_id:
    return jsonify({"error": "X-Discord-User-Id header required"}), 400
  user_id = resolve_user_id_by_discord(discord_user_id)
  if user_id is None:
    return jsonify(
        {"error": "Not registered. Link your nation with /register on Discord."}
    ), 404
  snap = nation_snapshot_for_bot(user_id)
  if not snap.get("id"):
    return jsonify({"error": "Could not load nation statistics."}), 500
  return jsonify(snap)


@bp.route("/api/bot/nation", methods=["GET"])
def bot_nation():
  err = _require_bot_secret()
  if err:
    return err
  identifier = request.args.get("identifier", "").strip()
  user_id = _resolve_nation_identifier(identifier)
  if user_id is None:
    return jsonify({"error": "Nation not found"}), 404
  
  # Check ownership
  discord_user_id = _discord_user_id_from_request()
  is_owner = False
  if discord_user_id:
      requester_id = resolve_user_id_by_discord(discord_user_id)
      if requester_id and str(requester_id) == str(user_id):
          is_owner = True
  
  snap = nation_snapshot_for_bot(user_id, full_detail=is_owner)
  if not snap.get("id"):
    return jsonify({"error": "Could not load nation statistics."}), 500
  return jsonify(snap)


@bp.route("/api/bot/world_stats", methods=["GET"])
def bot_world_stats():
  """World-level stats for the Q&A bot. Only what any logged-in player can
  already see on /countries, /coalitions and /rankings: counts, nation and
  coalition names, top-10 population/military/alliance boards. No gold,
  resources or anything per-nation private."""
  err = _require_bot_secret()
  if err:
    return err
  from influence_formula import influence_subquery_sql

  def _count(sql):
    try:
      row = QueryHelper.fetch_one(sql)
      return int(row[0]) if row else 0
    except Exception:
      logger.exception("world_stats count failed: %s", sql)
      return None

  def _rows(sql):
    try:
      return [list(r) for r in QueryHelper.fetch_all(sql)]
    except Exception:
      logger.exception("world_stats query failed")
      return []

  members_tbl = get_coalition_members_table() or "coalitions_legacy"
  member_influence_sql = influence_subquery_sql(f"SELECT userid FROM {members_tbl}")
  return jsonify({
      "nation_count": _count("SELECT COUNT(*) FROM users u WHERE u.auth_type IS DISTINCT FROM 'bot' AND NOT COALESCE(u.hidden_from_rankings, FALSE)"),
      "province_count": _count("SELECT COUNT(*) FROM provinces"),
      "coalition_count": _count("SELECT COUNT(*) FROM colNames"),
      "active_war_count": _count("SELECT COUNT(*) FROM wars WHERE peace_date IS NULL"),
      "nation_names": [r[0] for r in _rows("SELECT username FROM users ORDER BY id")],
      "coalition_names": [r[0] for r in _rows("SELECT name FROM colNames ORDER BY id")],
      "top_population": _rows(
          "SELECT u.username, COALESCE(SUM(p.population), 0) FROM users u "
          "JOIN provinces p ON u.id = p.userid WHERE u.auth_type IS DISTINCT FROM 'bot' AND NOT COALESCE(u.hidden_from_rankings, FALSE) GROUP BY u.id, u.username "
          "ORDER BY 2 DESC LIMIT 10"),
      "top_military": _rows(
          "SELECT u.username, COALESCE(SUM(um.quantity), 0) FROM users u "
          "JOIN user_military um ON u.id = um.user_id WHERE u.auth_type IS DISTINCT FROM 'bot' AND NOT COALESCE(u.hidden_from_rankings, FALSE) GROUP BY u.id, u.username "
          "ORDER BY 2 DESC LIMIT 10"),
      "top_alliances": _rows(
          f"SELECT c.name, ROUND(COALESCE(SUM(inf.influence), 0)) FROM colNames c "
          f"JOIN {members_tbl} cm ON c.id = cm.colid "
          f"LEFT JOIN {member_influence_sql} inf ON inf.user_id = cm.userid "
          f"AND NOT EXISTS (SELECT 1 FROM users hu WHERE hu.id = inf.user_id AND NOT (hu.auth_type IS DISTINCT FROM 'bot' AND NOT COALESCE(hu.hidden_from_rankings, FALSE))) "
          f"GROUP BY c.id, c.name ORDER BY 2 DESC LIMIT 10"),
  })


@bp.route("/api/bot/staff/nation", methods=["GET"])
def bot_staff_nation():
  """Full nation detail (treasury, military, resources, provinces, activity)
  for the staff Q&A bot. The wiki bot only calls this for Discord users
  holding a Moderator/Admin role, and only answers in staff channels or DMs."""
  err = _require_bot_secret()
  if err:
    return err
  identifier = request.args.get("identifier", "").strip()
  user_id = _resolve_nation_identifier(identifier)
  if user_id is None:
    return jsonify({"error": "Nation not found"}), 404
  # The resolver returns a string id; war rows carry int ids, so pass an int
  # or every war is reported from the defender's side.
  user_id = int(user_id)
  snap = nation_snapshot_for_bot(user_id, full_detail=True)
  if not snap.get("id"):
    return jsonify({"error": "Could not load nation statistics."}), 500
  snap = dict(snap)
  try:
    snap.update(_user_account_meta(user_id))
  except Exception as exc:
    logger.warning("staff nation meta failed for user %s: %s", user_id, exc)
  return jsonify(snap)


@bp.route("/api/bot/wars", methods=["GET"])
def bot_wars():
  err = _require_bot_secret()
  if err:
    return err
  identifier = request.args.get("nation", "").strip()
  if identifier:
    user_id = _resolve_nation_identifier(identifier)
  else:
    discord_user_id = _discord_user_id_from_request()
    if not discord_user_id:
      return jsonify({"error": "Register first or provide nation identifier"}), 400
    user_id = resolve_user_id_by_discord(discord_user_id)
  if user_id is None:
    return jsonify({"error": "Nation not found or not registered"}), 404
  return jsonify(
      {
        "nation_id": user_id,
        "wars": _list_active_wars(user_id),
      }
  )


@bp.route("/api/bot/resources", methods=["GET"])
def bot_resources():
  err = _require_bot_secret()
  if err:
    return err
  identifier = request.args.get("nation", "").strip()
  if identifier:
    user_id = _resolve_nation_identifier(identifier)
  else:
    discord_user_id = _discord_user_id_from_request()
    if not discord_user_id:
      return jsonify({"error": "Register first or provide nation identifier"}), 400
    user_id = resolve_user_id_by_discord(discord_user_id)
  if user_id is None:
    return jsonify({"error": "Nation not found or not registered"}), 404
  # Check ownership
  is_owner = False
  discord_user_id = _discord_user_id_from_request()
  if discord_user_id:
      requester_id = resolve_user_id_by_discord(discord_user_id)
      if requester_id and str(requester_id) == str(user_id):
          is_owner = True

  if not is_owner:
      return jsonify({"error": "Forbidden. You can only view your own resources."}), 403

  snap = _nation_snapshot(user_id, include_resources=True)
  return jsonify(snap)


_heuristics_rate_limits = {}
_heuristics_cleanup_time = 0.0
# Guards both of the above. Found during the account-cross-contamination
# investigation's follow-up sweep for the same unlocked-shared-dict hazard
# class as database.py's cache_response(): the eviction loop below builds
# `expired` from _heuristics_rate_limits.items() -- iterating that view
# while a concurrent request (this endpoint is real Discord-bot traffic,
# genuinely concurrent under gthread) inserts/deletes a key can raise
# "RuntimeError: dictionary changed size during iteration" mid-iteration,
# before the loop even reaches its own delete step.
_heuristics_lock = threading.Lock()

@bp.route("/api/bot/heuristics/sync", methods=["POST"])
def bot_heuristics_sync():
    global _heuristics_cleanup_time
    err = _require_bot_secret()
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    discord_user_id = str(payload.get("discord_user_id") or "").strip()
    action = str(payload.get("action") or "").strip()

    if not discord_user_id:
        return jsonify({"error": "discord_user_id required"}), 400

    if action == "xp_gain":
        now = time.time()
        with _heuristics_lock:
            if now - _heuristics_cleanup_time > 300:
                expired = [k for k, v in _heuristics_rate_limits.items() if now - v > 60]
                for k in expired:
                    del _heuristics_rate_limits[k]
                _heuristics_cleanup_time = now

            last_time = _heuristics_rate_limits.get(discord_user_id, 0)
            if now - last_time < 55:
                return jsonify({"error": "Rate limit exceeded"}), 429
            _heuristics_rate_limits[discord_user_id] = now
        
    user_id = resolve_user_id_by_discord(discord_user_id)
    if not user_id:
        return jsonify({"error": "User not linked"}), 404
        
    if action == "spam_warning":
        try:
            QueryHelper.execute("INSERT INTO news (destination_id, message) VALUES (%s, %s)",
                (user_id, "Discord Warning: You received a spam warning on our Discord server. Continued violations may lead to moderation action on the Discord server."))
        except:
            pass
        return jsonify({"ok": True, "message": "Spam warning synced"})
        
    elif action == "xp_gain":
        try:
            xp_amount = int(payload.get("xp_amount", 0))
        except (TypeError, ValueError):
            xp_amount = 0
        xp_amount = max(0, min(xp_amount, 50))
        try:
            from database import get_db_cursor
            from app_core.economy import ledger
            with get_db_cursor() as _db:
                ledger.credit_gold(_db, user_id, xp_amount * 10)
        except:
            pass
        return jsonify({"ok": True, "message": "XP synced to game economy"})
        
    return jsonify({"error": "Unknown action"}), 400


@bp.route("/api/bot/devlog", methods=["POST"])
def bot_post_devlog():
    """Mirror the weekly Discord recap into the in-game Devlog (see scripts/
    weekly_discord_announcement.sh). Exists because that script runs from a
    local launchd job that can't reach the production Postgres directly —
    it goes through this already-authenticated internal API instead, same
    as the Discord bot does for everything else here.
    """
    err = _require_bot_secret()
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    title = str(payload.get("title") or "").strip()
    body = str(payload.get("body") or "").strip()

    from app_core.community.repositories import (
        create_devlog_entry,
        TITLE_MAX_LENGTH,
        DEVLOG_BODY_MAX_LENGTH,
    )

    if not title or len(title) > TITLE_MAX_LENGTH:
        return jsonify({"error": f"title must be 1-{TITLE_MAX_LENGTH} chars"}), 400
    if not body or len(body) > DEVLOG_BODY_MAX_LENGTH:
        return jsonify({"error": f"body must be 1-{DEVLOG_BODY_MAX_LENGTH} chars"}), 400

    author_id = int(os.getenv("DEVLOG_AUTHOR_USER_ID", "1"))
    entry = create_devlog_entry(author_id, title, body)
    return jsonify({"ok": True, "id": entry["id"], "created_at": entry["created_at"].isoformat()})


# ---------------------------------------------------------------------------
# /bank-summary (Kurai, #suggestions 2026-09-26): per-member coalition bank
# activity over the last N hours, for the coalition's leader/deputies/bankers.
# ---------------------------------------------------------------------------

BANK_SUMMARY_ROLES = ("leader", "deputy_leader", "banker")
BANK_SUMMARY_MAX_HOURS = 720  # 30 days


def _new_member_summary(user_id: int, username: Optional[str]) -> Dict[str, Any]:
    return {
        "user_id": user_id,
        "username": username or f"Nation #{user_id}",
        "deposits": {},
        "withdrawals": {},
        "tax": 0,
        "trades": 0,
        "trade_gave": {},
        "trade_got": {},
    }


def aggregate_bank_summary(
    rows: List[Tuple[Any, ...]], trade_counts: Dict[int, int]
) -> List[Dict[str, Any]]:
    """Pure: fold grouped col_bank_transactions rows into one entry per member.

    rows: (user_id, username, category, direction, resource, total) where
    category is 'tax' | 'trade' | 'manual'. Tax rows are logged by the tax
    tick with resource='tax' (they are money). Trade legs: 'deposit' = the
    member gave the bank that resource, 'withdraw' = the member received it.
    trade_counts: {user_id: executed bank trades in the window}.
    Sorted busiest first (bank moves + trades, then tax paid), then by name.
    """
    members: Dict[int, Dict[str, Any]] = {}
    for user_id, username, category, direction, resource, total in rows:
        m = members.setdefault(user_id, _new_member_summary(user_id, username))
        total = int(total or 0)
        if category == "tax":
            m["tax"] += total
            continue
        if category == "trade":
            bucket = m["trade_gave"] if direction == "deposit" else m["trade_got"]
        else:
            bucket = m["deposits"] if direction == "deposit" else m["withdrawals"]
        bucket[resource] = bucket.get(resource, 0) + total
    for user_id, count in trade_counts.items():
        if user_id in members:
            members[user_id]["trades"] = int(count)
    def _sort_key(m):
        kinds = len(m["deposits"]) + len(m["withdrawals"]) + m["trades"]
        return (-kinds, -m["tax"], m["username"].lower())

    return sorted(members.values(), key=_sort_key)


def _col_bank_txn_has_kind(db) -> bool:
    db.execute(
        """
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'col_bank_transactions'
          AND column_name = 'kind'
        """
    )
    return db.fetchone() is not None


def coalition_bank_summary(discord_user_id: Optional[str], hours: Any) -> Tuple[int, Dict[str, Any]]:
    """Shared by the HTTP endpoint and the direct-DB bot backend.
    Returns (http_status, payload). Permission is enforced HERE (server side):
    the Discord account must be linked to a nation that is leader, deputy or
    banker of a coalition, and only that coalition's data is ever returned."""
    from database import get_db_cursor

    if not discord_user_id:
        return 400, {"error": "X-Discord-User-Id header required"}
    try:
        hours = int(hours)
    except (TypeError, ValueError):
        return 400, {"error": "hours must be a whole number."}
    if hours < 1 or hours > BANK_SUMMARY_MAX_HOURS:
        return 400, {"error": f"hours must be between 1 and {BANK_SUMMARY_MAX_HOURS}."}

    user_id = resolve_user_id_by_discord(discord_user_id)
    if user_id is None:
        return 404, {"error": "Not registered. Link your nation with /register first."}
    members_tbl = get_coalition_members_table()
    if not members_tbl:
        return 503, {"error": "Coalitions are unavailable right now."}

    with get_db_cursor() as db:
        db.execute(
            f"""
            SELECT m.colid, m.role, c.name
            FROM {members_tbl} m LEFT JOIN colNames c ON c.id = m.colid
            WHERE m.userid = %s
            """,
            (user_id,),
        )
        row = db.fetchone()
        if not row:
            return 403, {"error": "You're not in a coalition."}
        col_id, role, col_name = row
        if role not in BANK_SUMMARY_ROLES:
            return 403, {"error": "Only your coalition's leader, deputies and bankers can see the bank summary."}

        category = (
            "CASE WHEN t.resource = 'tax' THEN 'tax' "
            "WHEN t.kind = 'trade' THEN 'trade' ELSE 'manual' END"
            if _col_bank_txn_has_kind(db)
            else "CASE WHEN t.resource = 'tax' THEN 'tax' ELSE 'manual' END"
        )
        db.execute(
            f"""
            SELECT t.user_id, u.username, {category} AS category,
                   t.direction, t.resource, SUM(t.amount)
            FROM col_bank_transactions t
            LEFT JOIN users u ON u.id = t.user_id
            WHERE t.coalition_id = %s
              AND t.created_at >= NOW() - make_interval(hours => %s)
            GROUP BY t.user_id, u.username, 3, t.direction, t.resource
            """,
            (col_id, hours),
        )
        rows = db.fetchall()

        # Executed trades per member: one-off accepted trades + successful
        # recurring runs (to_regclass guards pre-0082/0086 databases).
        trade_counts: Dict[int, int] = {}
        db.execute(
            "SELECT to_regclass('public.col_bank_trades'), "
            "to_regclass('public.col_bank_recurring_trade_runs')"
        )
        has_trades, has_runs = db.fetchone()
        if has_trades:
            db.execute(
                """
                SELECT user_id, COUNT(*) FROM col_bank_trades
                WHERE coalition_id = %s AND status = 'accepted'
                  AND resolved_at >= NOW() - make_interval(hours => %s)
                GROUP BY user_id
                """,
                (col_id, hours),
            )
            for uid, n in db.fetchall():
                trade_counts[uid] = trade_counts.get(uid, 0) + int(n)
        if has_runs:
            db.execute(
                """
                SELECT t.user_id, COUNT(*)
                FROM col_bank_recurring_trade_runs r
                JOIN col_bank_recurring_trades t ON t.id = r.recurring_trade_id
                WHERE t.coalition_id = %s AND r.outcome = 'success'
                  AND r.executed_at >= NOW() - make_interval(hours => %s)
                GROUP BY t.user_id
                """,
                (col_id, hours),
            )
            for uid, n in db.fetchall():
                trade_counts[uid] = trade_counts.get(uid, 0) + int(n)

    members = aggregate_bank_summary(rows, trade_counts)
    return 200, {
        "coalition_id": col_id,
        "coalition_name": col_name,
        "hours": hours,
        "members": members,
        "total_tax": sum(m["tax"] for m in members),
    }


@bp.route("/api/bot/coalition_bank_summary", methods=["GET"])
def bot_coalition_bank_summary():
    err = _require_bot_secret()
    if err:
        return err
    try:
        status, payload = coalition_bank_summary(
            _discord_user_id_from_request(), request.args.get("hours", "24")
        )
    except Exception:
        logger.exception("/api/bot/coalition_bank_summary failed")
        return jsonify({"error": "Could not load the bank summary."}), 500
    return jsonify(payload), status


def register_bot_api_routes(app_instance):
  app_instance.register_blueprint(bp)

from app_core.economy import ledger


@bp.route("/api/bot/discussions", methods=["GET", "POST"])
def bot_public_discussions():
    """Only public Global Discussions. No login, account lookup or author selection."""
    import re
    from app_core.community.repositories import public_discussion_feed, reply_to_latest

    if not os.getenv("BOT_API_SECRET", "").strip():
        return jsonify(error="Disabled"), 503
    err = _require_bot_secret()
    if err:
        return err
    publisher = int(os.getenv("DEVLOG_AUTHOR_USER_ID", "1"))
    if request.method == "GET":
        response = jsonify(public_discussion_feed(publisher))
        response.headers["Cache-Control"] = "private, no-store"
        return response

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"thread", "latest", "reply"}:
        return jsonify(error="Invalid fields"), 400
    tid, expected, text = data["thread"], data["latest"], data["reply"]
    if (type(tid) is not int or not 0 < tid < 2**63 or
            type(expected) is not int or not 0 <= expected < 2**63 or
            not isinstance(text, str) or not 1 <= len(text.strip()) <= 480 or
            re.search(r"[@<>\x00-\x1f]|https?:|www\.|discord\.gg|\b\w+\.(com|org|io|net)\b", text, re.I)):
        return jsonify(error="Invalid reply"), 400
    result = reply_to_latest(tid, expected, publisher, "Affairs and Order team (automated) — " + text.strip())
    if not result:
        return jsonify(error="Discussion changed"), 409
    return jsonify(id=str(result["id"])), 201
