"""Red "problems" bar shown on every page (flag ``problems_bar``, ships OFF).

Only things that are hurting the nation right now: provinces without power,
rations that will not cover the next hour, and resources that run out within a
day at the current hourly loss. Hospitals and homes stay on the overview.

The page asks ``/api/problems`` after it has loaded, so no page render waits on
these numbers, and the answer is cached per nation.
"""
import logging

import variables

logger = logging.getLogger(__name__)

FLAG = "problems_bar"
CACHE_SECONDS = 120
RUNS_OUT_HOURS = 24
MAX_NAMED = 3
# rations has its own item; money and energy are not stockpiles that run out.
_NOT_STOCKPILES = ("money", "energy", "rations")


def enabled(user_id) -> bool:
    from app_core.feature_flags import is_on

    return is_on(FLAG, user_id)


def build_problems(user_id, province_health, rations_stock, rations_need,
                   resource_net, stocks):
    """Pure: returns a list of {"key", "icon", "text", "href"}, worst first."""
    items = []
    overview = f"/country/id={user_id}"

    dark = [r for r in (province_health or {}).get("rows", []) if not r.get("powered", True)]
    if dark:
        names = ", ".join(str(r["name"]) for r in dark[:MAX_NAMED])
        if len(dark) > MAX_NAMED:
            names += f" +{len(dark) - MAX_NAMED} more"
        items.append({
            "key": "power",
            "icon": "power_off",
            "text": f"No power: {names}",
            "href": f"/province/{dark[0]['id']}" if len(dark) == 1 else overview,
        })

    if rations_need and rations_stock < rations_need:
        items.append({
            "key": "rations",
            "icon": "restaurant",
            "text": f"Rations: {int(rations_stock):,} left, {int(rations_need):,} needed per hour",
            "href": overview,
        })

    short = []
    for name, net in (resource_net or {}).items():
        if name in _NOT_STOCKPILES or (net or 0) >= 0:
            continue
        hours = max(0, stocks.get(name, 0)) / -net
        if hours < RUNS_OUT_HOURS:
            short.append((hours, name))
    for hours, name in sorted(short):
        label = name.replace("_", " ").capitalize()
        left = "ran out" if hours < 1 else f"runs out in {int(hours)}h"
        items.append({
            "key": f"resource_{name}",
            "icon": "trending_down",
            "text": f"{label} {left}",
            "href": overview,
        })
    return items


def _load(user_id):
    from countries import get_revenue
    from database import get_request_cursor
    from app_core.economy.military_upkeep import military_upkeep_totals
    from app_core.economy.province_health import nation_province_health

    with get_request_cursor(read_only=True) as db:
        db.execute(
            "SELECT provinceName, id, population, CAST(citycount AS INTEGER), "
            "land, happiness, productivity FROM provinces WHERE userid=%s ORDER BY id",
            (user_id,),
        )
        provinces = db.fetchall()
        if not provinces:
            return []
        db.execute(
            "SELECT rd.name, COALESCE(ue.quantity, 0) FROM resource_dictionary rd "
            "LEFT JOIN user_economy ue ON ue.resource_id = rd.resource_id AND ue.user_id = %s",
            (user_id,),
        )
        stocks = {name: int(qty or 0) for name, qty in db.fetchall()}
        military = military_upkeep_totals(db, user_id).get("rations", 0)

    # Same sum as the overview page (services/country_service.py).
    citizens = sum(max(1, (p[2] or 0) // variables.RATIONS_PER) for p in provinces)
    revenue = get_revenue(user_id) or {}
    return build_problems(
        user_id,
        nation_province_health(user_id, provinces),
        stocks.get("rations", 0),
        citizens + military,
        revenue.get("net"),
        stocks,
    )


def nation_problems(user_id):
    """Cached list for one nation. Never raises: a broken bar just stays hidden."""
    from database import query_cache

    key = f"problems_bar_{user_id}"
    cached = query_cache.get(key)
    if cached is not None:
        return cached
    try:
        items = _load(user_id)
    except Exception:
        logger.exception("problems bar failed for user %s", user_id)
        return []
    query_cache.set(key, items, ttl_seconds=CACHE_SECONDS)
    return items
