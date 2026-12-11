from .repositories import (
    ALL_UNITS,
    STOCKPILE_UNITS,
    get_building_counts,
    get_user_units_with_stats,
    get_unit_costs,
    get_current_unit_quantity,
    mark_units_bought,
    seconds_until_sell_unlock,
    get_manpower_and_gold,
    get_resource_balances,
    adjust_resources_batch,
    remove_units,
    add_units,
    update_manpower_and_gold,
    insert_revenue,
    get_unit_id_by_name,
    get_user_stockpile,
    get_stockpile_quantity,
    move_stockpile_to_military,
)
from app_core.upgrades.services import get_upgrades
import variables

# Each carrier extends the reach of the owner's air wing -- reuses the same
# "building/unit raises another unit's cap" shape army_bases already uses
# for soldiers, rather than being a pure stat-stick.
CARRIER_AIR_CAPACITY_BONUS = 500

# Spy/counter-intel capacity per admin building (see compute_display_limits).
SPIES_PER_ADMIN_BUILDING = 10
# SAM batteries (air defense, migration 0084) are housed at army bases.
SAM_BATTERIES_PER_ARMY_BASE = 20
COUNTER_INTEL_PER_ADMIN_BUILDING = 10

# Raid fix (flag unit_sell_lock): units bought in the last SELL_LOCK_HOURS cannot be sold back.
# Upkeep is charged once an hour, so a lock longer than an hour means every unit pays at least
# one upkeep tick; this closes buy after the tick, raid, sell before the next one.
SELL_LOCK_HOURS = 2


def sell_lock_message(seconds_left):
    """Player-facing refusal for a sale inside the lock window."""
    minutes = max(1, int(-(-seconds_left // 60)))
    return f"Units you just bought cannot be sold yet. Try again in {minutes} min."

def compute_display_limits(cId, db, units_row=None, stockpile_row=None):
    """Return limits as shown on the military page."""
    army_bases, harbours, aerodomes, admin_buildings, silos = get_building_counts(db, cId)

    raw = units_row or {}
    military = {}
    for unit in ALL_UNITS:
        val = raw.get(unit, 0)
        military[unit] = val["quantity"] if isinstance(val, dict) else int(val or 0)

    # Land units
    soldiers = max(0, army_bases * 5000 - military["soldiers"])
    tanks = max(0, army_bases * 200 - military["tanks"])
    artillery = max(0, army_bases * 200 - military["artillery"])
    sam_batteries = max(0, army_bases * SAM_BATTERIES_PER_ARMY_BASE - military["sam_batteries"])

    # Air units share aerodome capacity, extended by any carriers owned
    air_units = military["fighters"] + military["bombers"] + military["apaches"]
    air_capacity = aerodomes * 100 + military["aircraft_carriers"] * CARRIER_AIR_CAPACITY_BONUS
    air_limit = max(0, air_capacity - air_units)
    bombers = air_limit
    fighters = air_limit
    apaches = air_limit

    # Naval units
    naval_units = military["submarines"] + military["destroyers"]
    naval_limit = max(0, harbours * 20 - naval_units)
    submarines = naval_limit
    destroyers = naval_limit
    cruisers = max(0, harbours * 10 - military["cruisers"])
    # Capital ships: rare, 1 per harbour
    aircraft_carriers = max(0, harbours - military["aircraft_carriers"])

    # Specials
    # Discord #military-recommendations 2026-09-16: one admin building now
    # oversees SPIES_PER_ADMIN_BUILDING spies (was 1). Counter-intelligence
    # agents share the same building-based ratio, as a separate pool.
    upgrades = get_upgrades(cId, db=db)
    spy_capacity = admin_buildings * SPIES_PER_ADMIN_BUILDING
    if upgrades.get("increasedfunding"):
        # +40% applies to the CAPACITY. It used to multiply the room left under
        # the un-boosted cap, so a nation above the base cap had 0 room and
        # could never replace a lost spy (player report 2026-11-18).
        spy_capacity = spy_capacity * 7 // 5
    spies = max(0, spy_capacity - military["spies"])
    counter_intel_agents = max(
        0,
        admin_buildings * COUNTER_INTEL_PER_ADMIN_BUILDING
        - military["counter_intel_agents"],
    )
    icbms = max(0, silos + 1 - military["icbms"])
    nukes = max(0, silos - military["nukes"])

    if not upgrades.get("icbmsilo"):
        icbms = 0

    if not upgrades.get("nucleartestingfacility"):
        nukes = 0

    # Stockpile-backed units: "limit" is however many are sitting in the
    # produce->stockpile->activate pipeline ready to activate, not a
    # building-capacity formula.
    stockpile = stockpile_row or {}
    kamikaze_drones = int(stockpile.get("kamikaze_drones", 0))
    cruise_missiles = int(stockpile.get("cruise_missiles", 0))

    return {
        "soldiers": soldiers,
        "tanks": tanks,
        "artillery": artillery,
        "bombers": bombers,
        "fighters": fighters,
        "apaches": apaches,
        "destroyers": destroyers,
        "cruisers": cruisers,
        "submarines": submarines,
        "spies": spies,
        "counter_intel_agents": counter_intel_agents,
        "sam_batteries": sam_batteries,
        "icbms": icbms,
        "nukes": nukes,
        "aircraft_carriers": aircraft_carriers,
        "kamikaze_drones": kamikaze_drones,
        "cruise_missiles": cruise_missiles,
    }

PROPAGANDA_SOLDIER_PRICE_FACTOR = 0.65  # Widespread Propaganda: soldiers cost 35% less


def _unit_gold_price(cId, units, price, db):
    """Gold price per unit for this player. Widespread Propaganda discounts
    soldiers (the military page already showed the discounted price but the
    purchase charged full). Buy and sell share this so there is no
    buy-cheap/sell-full arbitrage."""
    if units == "soldiers" and get_upgrades(cId, db=db).get("widespreadpropaganda"):
        return int(price * PROPAGANDA_SOLDIER_PRICE_FACTOR)
    return price


def process_sell_units(db, cId, units, wantedUnits, mildict):
    # Serializes all buy/sell/activate calls for this user (same lock key
    # and pattern as action_loop.py's build_structure/demolish_structure).
    # Found 2026-09-13: without this, two concurrent sell requests both read
    # the same currentUnits/gold before either commits, both pass their
    # affordability check, and both proceed -- remove_units() is a blind
    # `quantity = quantity - %s` with no floor (unlike gold, which is at
    # least GREATEST(0, ...)-clamped), so a raced double-sell could pay out
    # gold twice for units the account only had once, and could drive
    # user_military.quantity negative.
    db.execute("SELECT pg_advisory_xact_lock(%s)", (cId,))

    unit_costs = get_unit_costs(db, units, mildict)
    if not unit_costs:
        return False, "Unit definition not found or inactive"

    unit_id = unit_costs["unit_id"]
    currentUnits = get_current_unit_quantity(db, cId, unit_id)
    if wantedUnits > currentUnits:
        return False, f"Not enough {units} (have {currentUnits})"

    from app_core.feature_flags import is_on
    if is_on("unit_sell_lock", cId):
        wait = seconds_until_sell_unlock(db, cId, unit_id, SELL_LOCK_HOURS)
        if wait > 0:
            return False, sell_lock_message(wait)
    
    price = _unit_gold_price(cId, units, unit_costs["gold_cost"], db)
    resources = unit_costs["resource_costs"]
    manpower_per_unit = unit_costs["manpower_cost"]
    totalPrice = wantedUnits * price

    sell_deltas = {res: wantedUnits * amt for res, amt in resources.items()}
    from app_core.feature_flags import is_on
    if is_on("ledger_sellback_haircut", cId):
        # Ledger Lite: closes the buy-after-tick, raid, sell-back loop players reported.
        pct = variables.LEDGER_SELLBACK_PERCENT
        totalPrice = totalPrice * pct // 100
        sell_deltas = {res: amt * pct // 100 for res, amt in sell_deltas.items()}
    adjust_resources_batch(db, cId, sell_deltas)
    
    remove_units(db, cId, unit_id, wantedUnits)
    update_manpower_and_gold(db, cId, gold_delta=totalPrice, manpower_delta=(wantedUnits * manpower_per_unit))
    
    insert_revenue(db, cId, "revenue", f"Selling {wantedUnits} {units} for your military.", "", units, wantedUnits)
    return True, "Success"

def process_buy_units(db, cId, units, wantedUnits, mildict):
    # Same race found in process_sell_units above, mirror image: two
    # concurrent buy requests both read the same gold/manpower/resource
    # balances before either commits, both pass their affordability check,
    # and both call add_units() unconditionally -- update_manpower_and_gold's
    # GREATEST(0, ...) clamp stops gold from going negative, but does
    # nothing to stop the second request's add_units() call, so a raced
    # double-buy grants double the units for a single purchase's worth of
    # gold/resources. Serializing here matches build_structure's advisory
    # lock in action_loop.py.
    db.execute("SELECT pg_advisory_xact_lock(%s)", (cId,))

    unit_costs = get_unit_costs(db, units, mildict)
    if not unit_costs:
        return False, "Unit definition not found or inactive"

    units_dict, _ = get_user_units_with_stats(db, cId)
    limits = compute_display_limits(cId, db, units_dict)
    
    if wantedUnits > limits[units]:
        return False, f"Unit buy limit exceeded (allowed {limits[units]})"

    manpower_available, gold = get_manpower_and_gold(db, cId)
    price = _unit_gold_price(cId, units, unit_costs["gold_cost"], db)
    totalPrice = wantedUnits * price

    if totalPrice > gold:
        return False, f"Not enough money ({gold}/{totalPrice})"

    from app_core.military.manpower import (
        get_user_manpower_data,
        can_recruit,
        format_manpower_error,
    )

    mp_data = get_user_manpower_data(db, cId)
    allowed, needed_crew, free_crew = can_recruit(
        units, wantedUnits, mp_data["used"], mp_data["cap"]
    )
    if not allowed:
        return False, format_manpower_error(needed_crew, free_crew)

    manpower_per_unit = unit_costs["manpower_cost"]
    needed_manpower = wantedUnits * manpower_per_unit
    if needed_manpower > manpower_available:
        return False, f"Not enough manpower ({manpower_available}/{needed_manpower})"

    resources = unit_costs["resource_costs"]
    balances = get_resource_balances(db, cId, resources.keys())
    for resource, amount in resources.items():
        currentResources = balances.get(resource, 0)
        requiredResources = amount * wantedUnits

        if requiredResources > currentResources:
            return False, f"Not enough {resource} ({currentResources}/{requiredResources})"

    buy_deltas = {res: -(amt * wantedUnits) for res, amt in resources.items()}
    adjust_resources_batch(db, cId, buy_deltas)
    
    unit_id = unit_costs["unit_id"]
    add_units(db, cId, unit_id, wantedUnits)
    from app_core.feature_flags import is_on
    if is_on("unit_sell_lock", cId):
        mark_units_bought(db, cId, unit_id)
    update_manpower_and_gold(db, cId, gold_delta=-totalPrice, manpower_delta=-needed_manpower)
    
    insert_revenue(db, cId, "expense", f"Buying {wantedUnits} {units} for your military.", "", units, wantedUnits)
    return True, "Success"

def process_activate_units(db, cId, units, wantedUnits, mildict):
    """Move `wantedUnits` of a stockpile-backed unit (kamikaze_drones,
    cruise_missiles) from user_unit_stockpile into user_military. Gold-only:
    the resources were already spent when the drone site/missile battery
    manufactured the unit (app_core/game_ticks/unit_production.py)."""
    # Same race class as process_buy_units/process_sell_units above --
    # move_stockpile_to_military's UPDATE has no `WHERE quantity >= %s`
    # floor either, so two concurrent activations could double-grant units
    # from a single stockpile balance.
    db.execute("SELECT pg_advisory_xact_lock(%s)", (cId,))

    from app_core import nuke_rework

    if units not in STOCKPILE_UNITS and not nuke_rework.activatable(units, cId):
        return False, "This unit is not activated from a stockpile"

    unit_id = get_unit_id_by_name(db, units)
    if not unit_id:
        return False, "Unit definition not found or inactive"

    available = get_stockpile_quantity(db, cId, unit_id)
    if wantedUnits > available:
        return False, f"Not enough {units} in your stockpile (have {available})"

    price = int(mildict.get(units, {}).get("price", 0) or 0)
    totalPrice = wantedUnits * price

    _, gold = get_manpower_and_gold(db, cId)
    if totalPrice > gold:
        return False, f"Not enough money ({gold}/{totalPrice})"

    from app_core.military.manpower import (
        get_user_manpower_data,
        can_recruit,
        format_manpower_error,
    )

    mp_data = get_user_manpower_data(db, cId)
    allowed, needed_crew, free_crew = can_recruit(
        units, wantedUnits, mp_data["used"], mp_data["cap"]
    )
    if not allowed:
        return False, format_manpower_error(needed_crew, free_crew)

    move_stockpile_to_military(db, cId, unit_id, wantedUnits)
    update_manpower_and_gold(db, cId, gold_delta=-totalPrice, manpower_delta=0)

    insert_revenue(db, cId, "expense", f"Activating {wantedUnits} {units} from your stockpile.", "", units, wantedUnits)
    return True, "Success"
