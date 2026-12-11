from flask import Blueprint, session, request, redirect, render_template, flash
from influence_formula import influence_subquery_sql
from helpers import (
    login_required,
    error,
    get_flagname,
    check_required,
    get_influence,
    is_theme_v2_enabled,
)
from database import get_db_connection, get_request_cursor, rollback_db_cursor
from attack_scripts.Nations import (
    Economy as AttackEconomy,
    Economy,
    Nation as AttackNation,
    Military,
)
from attack_scripts import Nation
from app_core.economy import ledger
from app_core.visibility import UNTARGETABLE_MSG, is_untargetable
from app_core.vacation import (
    ON_VACATION_ATTACKER_MSG,
    ON_VACATION_DEFENDER_MSG,
    is_on_vacation,
    no_vacation,
)
import time
from datetime import datetime, timezone

from units import Units
import math
import random
import traceback

import variables
from wars import strike_building_cap
from wars.service import apply_building_damage, apply_population_strike
from wars import rules as war_rules
from app_core.world_affairs.services import log_event

# Add any other necessary imports here

# Define the wars Blueprint
wars_bp = Blueprint("wars", __name__)


# Peace offers show up here
@wars_bp.route("/peace_offers", methods=["POST", "GET"])
@login_required
def peace_offers():
    cId = session["user_id"]

    with get_request_cursor() as db:
        db.execute(
            "SELECT peace_offer_id FROM wars WHERE "
            "(attacker=(%s) OR defender=(%s)) AND peace_date IS NULL",
            (cId, cId),
        )
        peace_offers = db.fetchall()
        incoming_counter = 0
        outgoing_counter = 0

        incoming = {}
        outgoing = {}

        resources = []

        try:
            if peace_offers:
                # OPTIMIZATION: Batch fetch all peace offer data in fewer queries
                offer_ids = [o[0] for o in peace_offers if o[0] is not None]

                if offer_ids:
                    # Fetch all peace data at once
                    placeholders = ",".join(["%s"] * len(offer_ids))
                    db.execute(
                        (
                            "SELECT p.id, p.demanded_resources, p.demanded_amount, "
                            "p.author, u.username as author_name, w.attacker, "
                            "w.defender FROM peace p "
                            "JOIN users u ON p.author = u.id "
                            "JOIN wars w ON w.peace_offer_id = p.id "
                            "AND w.peace_date IS NULL "
                            "WHERE p.id IN (" + placeholders + ")"
                        ),
                        tuple(offer_ids),
                    )
                    peace_data = {row[0]: row for row in db.fetchall()}

                    # Fetch all user names we might need
                    all_user_ids = set()
                    for row in peace_data.values():
                        all_user_ids.add(row[5])  # attacker
                        all_user_ids.add(row[6])  # defender

                    if all_user_ids:
                        user_placeholders = ",".join(["%s"] * len(all_user_ids))
                        db.execute(
                            (
                                "SELECT id, username FROM users "
                                "WHERE id IN (" + user_placeholders + ")"
                            ),
                            tuple(all_user_ids),
                        )
                        usernames = {row[0]: row[1] for row in db.fetchall()}
                    else:
                        usernames = {}

                    for offer in peace_offers:
                        offer_id = offer[0]
                        if offer_id is None or offer_id not in peace_data:
                            continue

                        row = peace_data[offer_id]
                        (
                            _,
                            demanded_resources,
                            demanded_amount,
                            author_id,
                            author_name,
                            attacker,
                            defender,
                        ) = row

                        if author_id == cId:
                            target_dict = outgoing
                            outgoing_counter += 1
                        else:
                            target_dict = incoming
                            incoming_counter += 1

                        target_dict[offer_id] = {}

                        if demanded_resources:
                            resources = demanded_resources.split(",")
                            amounts = (
                                demanded_amount.split(",") if demanded_amount else []
                            )
                            target_dict[offer_id]["resource_count"] = len(resources)
                            target_dict[offer_id]["resources"] = resources
                            target_dict[offer_id]["amounts"] = amounts
                            if cId == author_id:
                                target_dict[offer_id]["owned"] = 1
                        else:
                            target_dict[offer_id]["peace_type"] = "white"

                        target_dict[offer_id]["author"] = [author_id, author_name]

                        if attacker == author_id:
                            receiver_id = defender
                        else:
                            receiver_id = attacker

                        target_dict[offer_id]["receiver_id"] = receiver_id
                        target_dict[offer_id]["receiver"] = usernames.get(
                            receiver_id, "Unknown"
                        )
        except (TypeError, AttributeError, IndexError, KeyError):
            return error(500, "Something went wrong.")

    if request.method == "POST":
        offer_id = request.form.get("peace_offer", None)

        # Validate inputs
        try:
            offer_id = int(offer_id)
        except (ValueError, TypeError):
            return error(400, "Invalid offer ID")

        decision = request.form.get("decision", None)

        # operate using a db connection (we need both cursor and
        # connection for set_peace)
        with get_db_connection() as connection:
            db = connection.cursor()

            # Make sure others can't accept/delete/etc. the peace
            # offer other than the participants
            db.execute(
                "SELECT id, attacker, defender, start_date FROM wars WHERE "
                "(attacker=(%s) OR defender=(%s)) AND peace_offer_id=(%s) "
                "AND peace_date IS NULL FOR UPDATE",
                (cId, cId, offer_id),
            )
            result = db.fetchone()
            if not result:
                return error(400, "Invalid peace offer")

            # load the offer author and desired resources
            db.execute(
                (
                    "SELECT author, demanded_resources, demanded_amount "
                    "FROM peace WHERE id=(%s)"
                ),
                (offer_id,),
            )
            row = db.fetchone()
            if not row:
                return error(400, "Invalid peace offer data")
            author_id = row[0]
            demanded_resources = row[1] or ""
            demanded_amount = row[2] or ""

            # Offer rejected or revoked
            if decision == "0":
                db.execute(
                    "UPDATE wars SET peace_offer_id=NULL WHERE peace_offer_id=(%s)",
                    (offer_id,),
                )
                db.execute("DELETE FROM peace WHERE id=(%s)", (offer_id,))
                return redirect("/peace_offers")

            # Make sure user is not author
            if author_id == cId:
                return error(403, "You can't accept your own offer.")

            # Offer accepted
            if decision == "1":
                # Minimum war duration (wars/rules.py): no 10-minute wars.
                if not war_rules.war_age_ok(result[3], time.time()):
                    return error(
                        403, war_rules.min_duration_error(result[3], time.time())
                    )
                # Parse resources/amounts into lists
                resources = (
                    [r for r in demanded_resources.split(",") if r]
                    if demanded_resources
                    else []
                )
                amounts = (
                    [a for a in demanded_amount.split(",") if a]
                    if demanded_amount
                    else []
                )

                # Validate EVERY term before moving anything, so a bad or
                # unaffordable later term can't leave an earlier one paid out
                # while the war stays open (half-applied accept).
                if len(amounts) != len(resources):
                    return error(400, "Invalid peace offer data")
                try:
                    required_amounts = [int(a) for a in amounts]
                except (ValueError, TypeError):
                    return error(400, "Invalid requested resource amount")
                if any(r < 0 for r in required_amounts):
                    return error(400, "Invalid requested resource amount")
                if len(set(resources)) != len(resources):
                    return error(400, "Invalid peace offer data")

                eco = AttackEconomy(cId)
                try:
                    resource_dict = eco.get_particular_resources(resources)
                except Exception:
                    rollback_db_cursor(db)
                    return error(400, "Invalid resource requested in peace offer")

                # If function returned a non-dict (e.g. empty or invalid result),
                # normalize it to a dict
                if not isinstance(resource_dict, dict):
                    resource_dict = {}

                for res, required in zip(resources, required_amounts):
                    available = resource_dict.get(res, 0)
                    if required > available:
                        return error(
                            400,
                            (
                                "Can't accept peace offer because you don't have the "
                                "required resources: "
                                f"{required} > {available}"
                            ),
                        )

                # Pay all terms inside this one transaction; any failure
                # (e.g. the cached balance was stale) rolls everything back.
                from app_core.market import give_resource

                for res, required in zip(resources, required_amounts):
                    if required <= 0:
                        continue
                    successful = give_resource(cId, author_id, res, required, cursor=db)
                    if successful is not True:
                        rollback_db_cursor(db)
                        return error(400, successful)

                # commit peace (we pass the DB cursor and real connection)
                AttackNation.set_peace(
                    db,
                    connection,
                    None,
                    {"option": "peace_offer_id", "value": offer_id},
                )
                try:
                    _record_peace_news(
                        db, cId, author_id, dict(zip(resources, amounts))
                    )
                except Exception:
                    rollback_db_cursor(db)
                try:
                    from database import invalidate_user_cache

                    invalidate_user_cache(cId)
                    invalidate_user_cache(author_id)
                except Exception:
                    pass
                return redirect("/peace_offers")

            return error(400, "No decision was made.")

    return render_template(
        "peace/peace_offers.html",
        cId=cId,
        incoming_peace_offers=incoming,
        outgoing_peace_offers=outgoing,
        incoming_counter=incoming_counter,
        outgoing_counter=outgoing_counter,
    )


def _record_peace_news(db, accepter_id, author_id, paid):
    """News for both sides when a peace offer ends a war (Silent, 2026-10-04)."""
    db.execute(
        "SELECT id, username FROM users WHERE id IN (%s, %s)", (accepter_id, author_id)
    )
    names = {row[0]: row[1] for row in db.fetchall()}
    accepter = names.get(accepter_id, "Unknown")
    author = names.get(author_id, "Unknown")
    terms = ", ".join(
        f"{int(a):,} {r.replace('_', ' ')}" for r, a in paid.items() if int(a or 0)
    )
    author_msg = f"🕊️ PEACE: {accepter} accepted your peace offer. The war is over." + (
        f" You received: {terms}." if terms else ""
    )
    accepter_msg = f"🕊️ PEACE: You accepted {author}'s peace offer. The war is over." + (
        f" You paid: {terms}." if terms else ""
    )
    db.execute(
        "INSERT INTO news (destination_id, message) VALUES (%s, %s), (%s, %s)",
        (author_id, author_msg, accepter_id, accepter_msg),
    )


def _parse_peace_terms(form, valid_resources):
    """Parse the demanded resources out of a peace form.

    Returns (resources, amounts, error_message). Only positive whole amounts
    are accepted: a negative demand would make the accepting side *receive*
    resources from the author (and was one half of a free-resource exploit).
    """
    resources = []
    amounts = []
    for resource in valid_resources:
        raw = form.get(resource, None)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            amo = int(str(raw).strip().replace(",", ""))
        except (ValueError, TypeError):
            return None, None, "Invalid offer!"
        if amo < 0:
            return None, None, "Peace demands can't be negative."
        if amo > PEACE_DEMAND_MAX:
            return None, None, "That demand is unrealistically large."
        if amo:
            resources.append(resource)
            amounts.append(amo)
    return resources, amounts, None


# Share of a bot's gold a single winning Loot-war attack can take (players: 10%).
BOT_LOOT_FRACTION = 0.02

# Upper bound on a single demanded amount (keeps the numbers sane in the
# peace_offers page and in int parsing).
PEACE_DEMAND_MAX = 10**13


# Send peace offer
@wars_bp.route("/send_peace_offer/<int:war_id>/<int:enemy_id>", methods=["POST"])
@login_required
def send_peace_offer(war_id, enemy_id):
    cId = session["user_id"]
    validResources = list(Economy.resources)
    validResources.append("money")
    resources, resources_amount, term_err = _parse_peace_terms(
        request.form, validResources
    )
    if term_err:
        return error(400, term_err)
    with get_request_cursor() as db:
        if not war_id:
            return error(400, "War id is invalid")
        db.execute(
            "SELECT attacker, defender, peace_offer_id, peace_date "
            "FROM wars WHERE id=%s FOR UPDATE",
            (war_id,),
        )
        war_row = db.fetchone()
        if not war_row:
            return error(404, "War not found")
        if cId not in (war_row[0], war_row[1]):
            return error(403, "You are not a participant in this war")
        if war_row[3]:
            return error(400, "This war already ended")
        # The receiver is whoever is on the other side of THIS war; never
        # trust the enemy id in the URL.
        enemy_id = war_row[1] if cId == war_row[0] else war_row[0]
        resources_string = ",".join(resources)
        amount_string = ",".join(str(a) for a in resources_amount)
        peace_offer_id = war_row[2]
        if not peace_offer_id:
            db.execute(
                (
                    "INSERT INTO peace (author,demanded_resources,demanded_amount) "
                    "VALUES ((%s),(%s),(%s)) RETURNING id"
                ),
                (cId, resources_string, amount_string),
            )
            peace_id_row = db.fetchone()
            if not peace_id_row:
                return error(500, "Failed to create peace offer")
            db.execute(
                "UPDATE wars SET peace_offer_id=(%s) WHERE id=(%s)",
                (peace_id_row[0], war_id),
            )
        else:
            # Re-offer replaces the terms of THIS war's offer only.
            db.execute(
                (
                    "UPDATE peace SET author=(%s),demanded_resources=(%s),"
                    "demanded_amount=(%s) WHERE id=(%s)"
                ),
                (cId, resources_string, amount_string, peace_offer_id),
            )
        db.execute("SELECT id, username FROM users WHERE id IN (%s, %s)", (cId, enemy_id))
        by_id = {int(row[0]): row[1] for row in db.fetchall()}
        sender_name = by_id.get(cId, str(cId))
        terms = ", ".join(
            f"{a:,} {r.replace('_', ' ')}" for r, a in zip(resources, resources_amount)
        )
        # In-game notice for the receiver (before this they only found out via
        # Discord or by opening /peace_offers by chance).
        db.execute(
            "INSERT INTO news (destination_id, message) VALUES (%s, %s)",
            (
                enemy_id,
                f"🕊️ PEACE OFFER: {sender_name} has offered peace"
                + (f", asking for {terms}" if terms else " with no demands")
                + ". Review it on the Peace Offers page.",
            ),
        )
        try:
            from app_core.discord_notify import notify_peace_offer

            notify_peace_offer(
                sender_name,
                by_id.get(enemy_id, str(enemy_id)),
            )
        except Exception:
            pass
    return redirect("/peace_offers")


# Kept for callers/tests that import it; the rule now applies to both sides.
AGGRESSOR_LOCK_SECONDS = war_rules.WAR_MIN_DURATION_SECONDS


def _load_war_for_surrender(db, war_id, cId):
    """Lock the war row; returns (row, error_response)."""
    db.execute(
        "SELECT attacker, defender, peace_date, start_date FROM wars "
        "WHERE id=%s FOR UPDATE",
        (war_id,),
    )
    row = db.fetchone()
    if not row:
        return None, error(404, "This war doesn't exist")
    if cId not in (row[0], row[1]):
        return None, error(403, "You are not a participant in this war.")
    if row[2]:
        return None, error(400, "This war already ended")
    return row, None


# Surrender (war rules overhaul, wars/rules.py): ending a war by surrender
# needs both sides. The losing side offers a conditional or unconditional
# surrender here; the other side accepts or rejects it below.
@wars_bp.route("/war/<int:war_id>/surrender", methods=["POST"])
@login_required
def surrender_war(war_id):
    cId = session["user_id"]
    if request.form.get("confirm") != "yes":
        return error(400, "Please confirm that you want to surrender.")
    kind = request.form.get("kind") or "conditional"
    if kind not in war_rules.SURRENDER_KINDS:
        return error(400, "Invalid surrender type.")
    with get_db_connection() as connection:
        db = connection.cursor()
        row, err = _load_war_for_surrender(db, war_id, cId)
        if err:
            return err
        now = time.time()
        if not war_rules.war_age_ok(row[3], now):
            return error(403, war_rules.min_duration_error(row[3], now))
        enemy_id = row[1] if cId == row[0] else row[0]
        db.execute(
            "INSERT INTO surrender_offers (war_id, surrendering_id, kind, created_at) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (war_id) DO UPDATE SET "
            "surrendering_id = EXCLUDED.surrendering_id, kind = EXCLUDED.kind, "
            "created_at = EXCLUDED.created_at",
            (war_id, cId, kind, now),
        )
        db.execute("SELECT username FROM users WHERE id=%s", (cId,))
        name_row = db.fetchone()
        name = name_row[0] if name_row else f"Nation {cId}"
        db.execute(
            "INSERT INTO news (destination_id, message) VALUES (%s, %s)",
            (
                enemy_id,
                f"🏳️ SURRENDER OFFER: {name} offered an {kind} surrender. "
                f"Accept or reject it on the war page (/war/{war_id}).",
            ),
        )
        connection.commit()
    flash(f"You offered an {kind} surrender. The war ends once your enemy accepts.")
    return redirect(f"/war/{war_id}")


@wars_bp.route("/war/<int:war_id>/surrender/respond", methods=["POST"])
@login_required
def respond_surrender(war_id):
    cId = session["user_id"]
    decision = request.form.get("decision")
    if decision not in ("accept", "reject"):
        return error(400, "No decision was made.")
    with get_db_connection() as connection:
        db = connection.cursor()
        # Row lock: a double-submit (or a peace accept / lethal attack racing
        # this request) waits here and then sees the war already ended.
        row, err = _load_war_for_surrender(db, war_id, cId)
        if err:
            return err
        db.execute(
            "SELECT surrendering_id, kind FROM surrender_offers WHERE war_id=%s",
            (war_id,),
        )
        offer = db.fetchone()
        if not offer:
            return error(400, "There is no pending surrender offer in this war.")
        loser_id, kind = offer
        if loser_id == cId:
            if decision == "reject":  # withdraw own offer
                db.execute("DELETE FROM surrender_offers WHERE war_id=%s", (war_id,))
                connection.commit()
                return redirect(f"/war/{war_id}")
            return error(403, "You can't accept your own surrender.")
        if decision == "reject":
            db.execute("DELETE FROM surrender_offers WHERE war_id=%s", (war_id,))
            db.execute(
                "INSERT INTO news (destination_id, message) VALUES (%s, %s)",
                (loser_id, "🏳️ Your surrender offer was rejected. The war goes on."),
            )
            connection.commit()
            return redirect(f"/war/{war_id}")
        now = time.time()
        if not war_rules.war_age_ok(row[3], now):
            return error(403, war_rules.min_duration_error(row[3], now))
        db.execute("DELETE FROM surrender_offers WHERE war_id=%s", (war_id,))
        from attack_scripts.war_orchestrator import conclude_war

        # The surrendering side loses: the acceptor takes the spoils
        # (reduced for conditional, full + military cap for unconditional).
        conclude_war(
            db, war_id, cId, loser_id, surrendered=True, surrender_kind=kind
        )
        connection.commit()
    try:
        from database import invalidate_user_cache

        invalidate_user_cache(cId)
        invalidate_user_cache(loser_id)
    except Exception:
        pass
    flash("You accepted the surrender. The war is over.")
    return redirect("/wars")


# War details page
@wars_bp.route("/war/<int:war_id>", methods=["GET"])
@login_required
def war_with_id(war_id):
    with get_request_cursor() as db:
        # Single query to get all war data
        db.execute(
            (
                "SELECT id, attacker, defender, war_type, agressor_message, "
                "peace_date, attacker_morale, "
                "defender_morale, start_date FROM wars WHERE id=(%s)"
            ),
            (war_id,),
        )
        war = db.fetchone()
        if not war:
            return error(404, "This war doesn't exist")

        # Unpack war data (tuple access by position)
        (
            war_id_db,
            attacker,
            defender,
            war_type,
            agressor_message,
            peace_date,
            attacker_morale,
            defender_morale,
            start_date,
        ) = war

        if peace_date:
            return "This war already ended"

        cId = session["user_id"]

        # Single query to get both usernames
        db.execute(
            "SELECT id, username FROM users WHERE id IN (%s, %s)", (attacker, defender)
        )
        user_rows = db.fetchall()
        usernames = {row[0]: row[1] for row in user_rows}
        attacker_name = usernames.get(attacker, "Unknown")
        defender_name = usernames.get(defender, "Unknown")

        defender_info = {"morale": defender_morale, "blockaded": False, "blockaded_until": None}
        attacker_info = {"morale": attacker_morale, "blockaded": False, "blockaded_until": None}

        from wars.action_points import war_combat_columns_exist, _ensure_utc
        if war_combat_columns_exist(db):
            db.execute("SELECT attacker_blockaded, defender_blockaded FROM wars WHERE id = %s", (war_id,))
            b_row = db.fetchone()
            if b_row:
                now_utc = datetime.now(timezone.utc)
                if b_row[0] and _ensure_utc(b_row[0]) > now_utc:
                    attacker_info["blockaded"] = True
                    attacker_info["blockaded_until"] = _ensure_utc(b_row[0]).strftime("%d %b %H:%M UTC")
                if b_row[1] and _ensure_utc(b_row[1]) > now_utc:
                    defender_info["blockaded"] = True
                    defender_info["blockaded_until"] = _ensure_utc(b_row[1]).strftime("%d %b %H:%M UTC")

        if cId == defender:
            cId_type = "defender"
        elif cId == attacker:
            cId_type = "attacker"
        else:
            cId_type = "spectator"

        attacker_flag = get_flagname(attacker)
        defender_flag = get_flagname(defender)
        template = "war_v2.html" if is_theme_v2_enabled("wars") else "war.html"

        # Anyone can watch a war; only the two sides get the attack, spy and
        # peace controls. Spectators must not touch session["enemy_id"], which
        # the attack flow trusts.
        if cId_type == "spectator":
            return render_template(
                template,
                attacker_flag=attacker_flag,
                defender_flag=defender_flag,
                defender_info=defender_info,
                defender=defender,
                attacker_info=attacker_info,
                attacker=attacker,
                war_id=war_id,
                attacker_name=attacker_name,
                defender_name=defender_name,
                war_type=war_type,
                agressor_message=agressor_message,
                cId_type=cId_type,
            )

        enemy_id = defender if cId == attacker else attacker
        session["enemy_id"] = enemy_id
        db.execute(
            "SELECT COALESCE(um.quantity, 0) FROM unit_dictionary ud "
            "LEFT JOIN user_military um ON um.unit_id = ud.unit_id AND um.user_id = %s "
            "WHERE LOWER(ud.name) = 'spies' AND ud.is_active = TRUE",
            (cId,),
        )
        spy_result = db.fetchone()
        spyCount = spy_result[0] if spy_result else 0
        spyPrep = 1
        eSpyCount = 0
        eDefcon = 1
        if eSpyCount == 0:
            successChance = 100
        else:
            successChance = spyCount * spyPrep / eSpyCount / eDefcon
        from app_core.game_ticks.war_expiry import format_war_auto_end
        auto_end_text = format_war_auto_end(start_date)

        surrender_offer = None
        try:
            db.execute(
                "SELECT surrendering_id, kind FROM surrender_offers WHERE war_id=%s",
                (war_id,),
            )
            so = db.fetchone()
            if so:
                surrender_offer = {"mine": so[0] == cId, "kind": so[1]}
        except Exception:
            rollback_db_cursor(db)

        return render_template(
            template,
            attacker_flag=attacker_flag,
            defender_flag=defender_flag,
            defender_info=defender_info,
            defender=defender,
            attacker_info=attacker_info,
            attacker=attacker,
            war_id=war_id,
            attacker_name=attacker_name,
            defender_name=defender_name,
            war_type=war_type,
            agressor_message=agressor_message,
            cId_type=cId_type,
            spyCount=spyCount,
            successChance=successChance,
            peace_to_send=enemy_id,
            surrender_offer=surrender_offer,
            repeat_attack=_repeat_attack_ctx(war_id),
            auto_end_text=auto_end_text,
        )


# ...existing code...


# "Repeat last attack" (Silent, 2026-10-04): raiding meant walking
# war -> warchoose -> waramount (-> wartarget) -> warResult for every single
# strike. The last attack sent in each war is remembered in the session so
# it can be fired again in one click from the war page or the result page.
_LAST_ATTACK_MAX_WARS = 10


def _remember_last_attack(war_id, entry):
    if not war_id:
        return
    store = dict(session.get("last_attack") or {})
    key = str(war_id)
    store.pop(key, None)
    store[key] = entry
    while len(store) > _LAST_ATTACK_MAX_WARS:
        store.pop(next(iter(store)))
    session["last_attack"] = store


def _last_attack_for(war_id):
    if not war_id:
        return None
    entry = (session.get("last_attack") or {}).get(str(war_id))
    if not isinstance(entry, dict) or not entry.get("units"):
        return None
    return entry


def _last_attack_label(entry):
    parts = [
        f"{int(q):,} {u.replace('_', ' ')}"
        for u, q in (entry.get("units") or {}).items()
        if int(q or 0) > 0
    ]
    label = ", ".join(parts) or "nothing"
    if entry.get("target"):
        label += f" at their {entry['target'].replace('_', ' ')}"
    return label


def _repeat_attack_ctx(war_id):
    entry = _last_attack_for(war_id)
    if not entry:
        return None
    return {"war_id": war_id, "label": _last_attack_label(entry)}


@wars_bp.route("/war/<int:war_id>/repeat_attack", methods=["POST"])
@login_required
@no_vacation
def repeat_attack(war_id):
    """Re-send the last attack made in this war with one click. Amounts are
    capped at what's still owned, so losses from the previous strike don't
    turn the button into an error.

    No @check_required here: warResult() pops session["enemy_id"] once a
    battle resolves, so that guard bounced "Attack again" to /wars (player
    report 2026-11-18). The enemy is derived from the war row below, and
    _claim_attack_slot() still limits each prepared attack to one resolution."""
    cId = session["user_id"]
    entry = _last_attack_for(war_id)
    if not entry:
        return error(400, "No previous attack to repeat in this war.")
    with get_request_cursor() as db:
        db.execute(
            "SELECT attacker, defender FROM wars WHERE id=%s AND peace_date IS NULL",
            (war_id,),
        )
        row = db.fetchone()
    if not row or cId not in (row[0], row[1]):
        return error(400, "This war is over or you're not in it.")
    eId = row[1] if cId == row[0] else row[0]

    wanted = {u: int(q or 0) for u, q in (entry.get("units") or {}).items()}
    if any(u not in Military.allUnits for u in wanted):
        return error(400, "Invalid unit type!")
    owned = Military.get_military(cId)
    owned.update(Military.get_special(cId))
    units = {u: min(q, int(owned.get(u, 0) or 0)) for u, q in wanted.items()}
    if not sum(units.values()):
        return error(400, "You have none of those units left to send.")

    attack_units = Units(cId, war_id=war_id)
    if entry.get("special"):
        target = entry.get("target")
        if len(units) != 1 or not target or target not in Military.allUnits:
            return error(400, "Invalid attack request. Please start again.")
        err = attack_units.attach_units(units, 1)
        if err:
            return error(400, err)
        session["enemy_id"] = eId
        session["war_domain"] = None
        session["attack_units"] = attack_units.session_dict()
        _stamp_attack_session()
        return _resolve_special_attack(attack_units, eId, target)

    domain = entry.get("domain")
    if domain not in Military.ATTACK_UNITS or any(
        u not in Military.ATTACK_UNITS[domain] for u in units
    ) or not units:
        return error(400, "Invalid attack request. Please start again.")
    err = attack_units.attach_units(units, len(units))
    if err:
        return error(400, err)

    from wars.action_points import spend_action_points
    with get_request_cursor() as db:
        ok_ap, ap_err = spend_action_points(db, war_id, cId, domain, 3)
        if not ok_ap:
            return error(400, ap_err)

    session["enemy_id"] = eId
    session["war_domain"] = domain
    session["attack_units"] = attack_units.session_dict()
    _stamp_attack_session()
    return redirect("/warResult")



@wars_bp.route("/war/<int:war_id>/attack", methods=["GET", "POST"])
@login_required
@no_vacation
def war_attack(war_id):
    cId = session["user_id"]
    with get_request_cursor() as db:
        db.execute(
            "SELECT id, attacker, defender, war_type, peace_date FROM wars WHERE id = %s",
            (war_id,),
        )
        war_row = db.fetchone()
        if not war_row:
            return error(404, "This war doesn't exist")
        w_id, attacker_id, defender_id, war_type, peace_date = war_row
        if peace_date:
            return error(400, "This war already ended")
        if cId not in (attacker_id, defender_id):
            return error(403, "You are not a participant in this war.")

        eId = defender_id if cId == attacker_id else attacker_id
        session["enemy_id"] = eId

        from wars.action_points import (
            get_war_combat_status,
            spend_action_points,
            dig_in,
            recon_flight,
        )

        def _render_attack_page(error_msg=None, form_vals=None, active_tab="ground"):
            db.execute("SELECT username FROM users WHERE id = %s", (eId,))
            u_row = db.fetchone()
            enemy_name = u_row[0] if u_row else "Unknown"

            normal_units = Military.get_military(cId)
            special_units = Military.get_special(cId)
            owned = normal_units.copy()
            owned.update(special_units)

            status = get_war_combat_status(db, war_id, cId)

            return render_template(
                "war_attack.html",
                war_id=war_id,
                enemy_name=enemy_name,
                owned=owned,
                status=status,
                active_tab=active_tab,
                error_message=error_msg,
                form_values=form_vals or {},
            )

        if request.method == "GET":
            return _render_attack_page()

        action = request.form.get("action", "attack")
        if action == "dig_in":
            ok, msg, new_lvl = dig_in(db, war_id, cId)
            if not ok:
                return _render_attack_page(error_msg=msg, form_vals=request.form)
            flash(msg)
            return redirect(f"/war/{war_id}/attack")

        if action == "recon_flight":
            ok, msg, new_intel = recon_flight(db, war_id, cId)
            if not ok:
                return _render_attack_page(error_msg=msg, form_vals=request.form)
            flash(msg)
            return redirect(f"/war/{war_id}/attack")

        attack_type = request.form.get("attack_type") or "ground"

        if attack_type == "special":
            special_unit = request.form.get("special_unit") or "icbms"
            if special_unit == "nukes":
                return redirect(f"/nuclear_strike/{war_id}")
            if special_unit != "icbms":
                return _render_attack_page(error_msg="Invalid special unit selected", form_vals=request.form, active_tab="special")
            from app_core import missile_pause
            if missile_pause.paused(cId):
                return _render_attack_page(error_msg=missile_pause.MESSAGE, form_vals=request.form, active_tab="special")

            amount_str = request.form.get("amount") or request.form.get(special_unit)
            try:
                amount = int(amount_str or 0)
            except (ValueError, TypeError):
                return _render_attack_page(error_msg="Unit amount must be a valid number", form_vals=request.form, active_tab="special")

            if amount <= 0:
                return _render_attack_page(error_msg="Can't attack because you haven't sent any units", form_vals=request.form, active_tab="special")

            normal_units = Military.get_military(cId)
            special_units = Military.get_special(cId)
            owned = normal_units.copy()
            owned.update(special_units)
            if amount > owned.get("icbms", 0):
                return _render_attack_page(error_msg=f"You only own {owned.get('icbms', 0)} ballistic missiles", form_vals=request.form, active_tab="special")

            target = request.form.get("targeted_unit")
            if not target or target not in Military.allUnits:
                return _render_attack_page(error_msg="Please select a target unit type", form_vals=request.form, active_tab="special")

            attack_units = Units(cId, war_id=war_id)
            err_valid = attack_units.attach_units({special_unit: amount}, 1)
            if err_valid:
                return _render_attack_page(error_msg=err_valid, form_vals=request.form, active_tab="special")

            session["enemy_id"] = eId
            session["war_domain"] = None
            session["attack_units"] = attack_units.session_dict()
            _stamp_attack_session()
            return _resolve_special_attack(attack_units, eId, target)

        if attack_type not in Military.ATTACK_UNITS:
            return _render_attack_page(error_msg="Please select an attack type (Ground, Naval, or Air)", form_vals=request.form, active_tab=attack_type)

        domain = attack_type
        domain_units = Military.ATTACK_UNITS[domain]
        selected_units = {}
        for u in domain_units:
            # helicopters sit in both the Ground and Air panels of the form;
            # the Ground copy is posted as ground_apaches
            raw_amt = request.form.get("ground_apaches" if (domain == "ground" and u == "apaches") else u)
            try:
                selected_units[u] = int(raw_amt or 0)
            except (ValueError, TypeError):
                return _render_attack_page(error_msg="Unit amount entered was not a number", form_vals=request.form, active_tab=domain)

        if not sum(selected_units.values()):
            return _render_attack_page(error_msg="Can't attack because you haven't sent any units", form_vals=request.form, active_tab=domain)

        attack_units = Units(cId, war_id=war_id)
        err_valid = attack_units.attach_units(selected_units, len(selected_units))
        if err_valid:
            return _render_attack_page(error_msg=err_valid, form_vals=request.form, active_tab=domain)

        ok_ap, ap_err = spend_action_points(db, war_id, cId, domain, 3)
        if not ok_ap:
            return _render_attack_page(error_msg=ap_err, form_vals=request.form, active_tab=domain)

        session["enemy_id"] = eId
        session["war_domain"] = domain
        session["attack_units"] = attack_units.session_dict()
        _stamp_attack_session()
        return redirect("/warResult")


def _stamp_attack_session():
    """Mark when this attack was prepared. The attack lives in the signed
    client-side session cookie, so a player can keep an old copy and replay
    it; the stamp lets _claim_attack_slot() refuse any cookie that was issued
    before the war's most recent resolved attack."""
    session["attack_issued_at"] = time.time()


def _claim_attack_slot(db, war_id):
    """Atomically claim the right to resolve ONE attack for `war_id`.

    Succeeds only if no attack in this war has resolved since the attack in
    the session was prepared (see _stamp_attack_session), so each prepared
    attack resolves at most once: double-clicks, two tabs and replays of a
    saved cookie all lose. Postgres serializes concurrent UPDATEs of the war
    row, so the loser re-checks against the winner's committed timestamp."""
    try:
        issued_at = float(session.get("attack_issued_at") or 0)
    except (TypeError, ValueError):
        issued_at = 0.0
    now_ts = time.time()
    db.execute(
        """
        UPDATE wars SET last_attack_resolved_at = %s
        WHERE id = %s
          AND peace_date IS NULL
          AND (last_attack_resolved_at IS NULL OR last_attack_resolved_at < %s)
        RETURNING id
        """,
        (now_ts, war_id, issued_at),
    )
    return db.fetchone() is not None


def _enemy_in_active_war(db, war_id, user_id):
    """The opponent of `user_id` in the still-running war `war_id`, or None
    if the war is over/unknown or `user_id` is not one of its two sides."""
    db.execute(
        "SELECT attacker, defender FROM wars WHERE id=%s AND peace_date IS NULL",
        (war_id,),
    )
    row = db.fetchone()
    if not row or user_id not in (row[0], row[1]):
        return None
    return row[1] if user_id == row[0] else row[0]


@wars_bp.route("/warchoose/<int:war_id>", methods=["GET", "POST"])
@login_required
@check_required
def warChoose(war_id):
    cId = session["user_id"]
    if request.method == "GET":
        return redirect(f"/war/{war_id}/attack")
    elif request.method == "POST":
        # The war must be running and the caller one of its two sides; the
        # enemy is derived from the war, never from whatever the session
        # last held (otherwise AP of one war could be spent on a fight with
        # someone else, and special units fired outside any war).
        with get_request_cursor() as db:
            enemy_id = _enemy_in_active_war(db, war_id, cId)
        if enemy_id is None:
            return error(400, "This war is over or you are not part of it.")
        selected_units = {}
        special_unit = request.form.get("special_unit")

        if special_unit == "nukes":
            # Nukes hit one chosen province via the nuclear strike planner
            # (two-step confirm + influence cost), never the unit-fight path.
            return redirect(f"/nuclear_strike/{war_id}")
        if special_unit:
            # Only ballistic missiles go through the unit-fight path. Any other
            # string used to be accepted and fired as a free strike.
            if special_unit != "icbms":
                return error(400, "Invalid special unit selected")
            from app_core import missile_pause
            if missile_pause.paused(session.get("user_id")):
                return error(403, missile_pause.MESSAGE)
            selected_units[special_unit] = 0
            unit_amount = 1
            session["war_domain"] = None
        else:
            # The attacker declares one attack domain (ground/naval/air) for
            # this strike. That domain's 3 unit types are used automatically
            # — a destroyer can't be sent to a ground invasion it can't
            # reach, so there's nothing left to hand-pick once the domain is
            # chosen.
            domain = request.form.get("domain")
            if domain not in Military.ATTACK_UNITS:
                return error(
                    400, "Please select an attack type (Ground, Naval, or Air)"
                )
            for unit in Military.ATTACK_UNITS[domain]:
                selected_units[unit] = 0
            unit_amount = len(selected_units)
            session["war_domain"] = domain
        attack_units = Units(cId, war_id=war_id)
        return_error = attack_units.attach_units(selected_units, unit_amount)
        if return_error:
            return error(400, return_error)
        session["enemy_id"] = enemy_id
        session["attack_units"] = attack_units.session_dict()
        _stamp_attack_session()
        return redirect("/waramount")


@wars_bp.route("/waramount", methods=["GET", "POST"])
@login_required
@check_required
@no_vacation
def warAmount():
    cId = session["user_id"]
    attack_unit_session = session.get("attack_units")
    if not attack_unit_session:
        return error(
            400,
            "No attack units selected. Please start again.",
        )
    try:
        attack_units = Units.rebuild_from_dict(attack_unit_session)
    except Exception:
        return error(
            400,
            "Attack session expired. Please start again.",
        )
    if not attack_units.selected_units:
        return error(
            400,
            "No attack units selected. Please start again.",
        )
    if request.method == "GET":
        unitamounts = Military.get_particular_units_list(
            cId, attack_units.selected_units_list
        )
        template = "waramount_v2.html" if is_theme_v2_enabled("wars") else "waramount.html"
        return render_template(
            template,
            selected_units=attack_units.selected_units_list,
            unit_range=len(unitamounts),
            unitamounts=unitamounts,
            unit_interfaces=Units.allUnitInterfaces,
        )
    elif request.method == "POST":
        selected_units = attack_units.selected_units.copy()
        units_name = list(selected_units.keys())
        if len(units_name) == 3:
            for unit in units_name:
                if unit not in Military.allUnits:
                    return error(400, "Invalid unit type!")
                unit_amount = request.form.get(unit)
                try:
                    selected_units[unit] = int(unit_amount)
                except (ValueError, TypeError):
                    return error(400, "Unit amount entered was not a number")
            if not sum(selected_units.values()):
                return error(400, "Can't attack because you haven't sent any units")
            err_valid = attack_units.attach_units(selected_units, 3)
            if err_valid:
                return error(400, err_valid)
            # If war_id is present, spend AP atomically
            if attack_units.war_id and session.get("war_domain"):
                from wars.action_points import spend_action_points
                with get_request_cursor() as db:
                    # Validate before spending: war still running, we are in
                    # it, and the session's enemy is that war's opponent.
                    enemy_now = _enemy_in_active_war(db, attack_units.war_id, cId)
                    if enemy_now is None or enemy_now != session.get("enemy_id"):
                        return error(
                            400, "This war is over or no longer matches your attack."
                        )
                    ok_ap, ap_err = spend_action_points(
                        db, attack_units.war_id, cId, session["war_domain"], 3
                    )
                    if not ok_ap:
                        return error(400, ap_err)
            session["attack_units"] = attack_units.session_dict()
            return redirect("/warResult")
        elif len(units_name) == 1:
            amount_str = request.form.get(units_name[0])
            if not amount_str:
                return error(400, "Can't attack because you haven't sent any units")
            try:
                amount = int(amount_str)
            except (ValueError, TypeError):
                return error(400, "Unit amount must be a valid number")
            if not amount:
                return error(400, "Can't attack because you haven't sent any units")
            selected_units[units_name[0]] = amount
            err_valid = attack_units.attach_units(selected_units, 1)
            if err_valid:
                return error(400, err_valid)
            session["attack_units"] = attack_units.session_dict()
            return redirect("/wartarget")
        else:
            return error(400, "Invalid attack request. Please start again.")


def _resolve_special_attack(attack_units, eId, target):
    """Fire a special-unit strike at one enemy unit type (wartarget POST and
    the repeat-attack button both land here)."""
    # Temporary pause (flag pause_missile_launches). This is the one place every ICBM
    # strike goes through, so it is blocked here before anything is spent or damaged.
    from app_core import missile_pause

    if missile_pause.paused(session.get("user_id")):
        return error(403, missile_pause.MESSAGE)
    # Flag icbm_action_points (ships OFF, wars/icbm_action_points.py).
    from wars import icbm_action_points

    attacker_id = session.get("user_id")
    charge_ap = "icbms" in (
        attack_units.selected_units_list or []
    ) and icbm_action_points.enabled(attacker_id)
    if charge_ap and attack_units.war_id is None:
        return error(400, "Invalid attack request. Please start again.")
    target_amount = Military.get_particular_units_list(eId, [target])
    defender = Units(eId, {target: target_amount[0]}, selected_units_list=[target])
    # FIXED 2026-09-23: same replay race as warResult() (see its
    # docstring for the full mechanism) -- attack_units is sourced
    # from the client-side signed session cookie with no server-side
    # session store, and this POST route has no idempotency check
    # before Military.special_fight() applies casualties/infra damage
    # and decrements the attacker's special unit via its own
    # independent, immediately-committing connection. A double-click
    # or resubmitted POST carrying the same still-valid stale cookie
    # could apply a second round of damage from a single special
    # attack (e.g. a nuke/ICBM sent via this legacy special-unit path,
    # separate from the dedicated /nuclear_strike route also fixed
    # this session). Reuses the same wars.last_attack_resolved_at gate
    # (migrations/0081) added for warResult -- one shared "has this
    # war's most recent attack already been resolved" gate covers
    # both paths a war's combat can be resolved through.
    if attack_units.war_id is not None:
        with get_request_cursor() as db:
            if charge_ap:
                from wars.action_points import spend_action_points

                # Before the replay guard: being short of points must not use it up.
                ok_ap, ap_err = spend_action_points(
                    db,
                    attack_units.war_id,
                    attacker_id,
                    icbm_action_points.ICBM_AP_BRANCH,
                    icbm_action_points.ICBM_AP_COST,
                )
                if not ok_ap:
                    db.connection.rollback()
                    return error(400, ap_err)
            if not _claim_attack_slot(db, attack_units.war_id):
                if charge_ap:
                    db.connection.rollback()  # a replay must not cost points
                session.pop("attack_units", None)
                session.pop("enemy_id", None)
                session.pop("war_domain", None)
                return error(
                    400,
                    "This attack was already resolved. Please start a new attack.",
                )
            # Commit the guard now: special_fight() updates this same wars
            # row on its own connection, and an uncommitted row lock here
            # makes it wait on us until the 30s statement timeout.
            db.connection.commit()

    requested = {u: int(q or 0) for u, q in (attack_units.selected_units or {}).items()}
    special_fight_result = Military.special_fight(
        attack_units, defender, defender.selected_units_list[0]
    )
    if isinstance(special_fight_result, str):
        if charge_ap:  # nothing was fired
            with get_request_cursor() as db:
                icbm_action_points.refund(db, attack_units.war_id, attacker_id)
                db.connection.commit()
        return special_fight_result

    if attack_units.war_id is not None:
        from wars.action_points import consume_intel_on_attack
        with get_request_cursor() as db:
            consume_intel_on_attack(db, attack_units.war_id, session["user_id"])
            db.connection.commit()

    _remember_last_attack(
        attack_units.war_id, {"special": True, "units": requested, "target": target}
    )
    session["from_wartarget"] = special_fight_result
    return redirect("/warResult")


@wars_bp.route("/wartarget", methods=["GET", "POST"])
@login_required
def warTarget():
    cId = session["user_id"]
    eId = session.get("enemy_id")
    if eId is None:
        return error(400, "No enemy selected. Please start again.")
    if request.method == "GET":
        with get_request_cursor() as db:
            db.execute(
                "SELECT * FROM spyinfo WHERE spyer=(%s) AND spyee=(%s)",
                (
                    cId,
                    eId,
                ),
            )
            revealed_info = db.fetchall()
        needed_types = [
            "soldiers",
            "tanks",
            "artillery",
            "fighters",
            "bombers",
            "apaches",
            "destroyers",
            "cruisers",
            "submarines",
        ]
        units = {t: "?" for t in needed_types}
        return render_template(
            "wartarget.html",
            units=units,
            revealed_info=revealed_info,
            needed_types=needed_types,
        )
    if request.method == "POST":
        target = request.form.get("targeted_unit")
        if not target or target not in Military.allUnits:
            return error(400, "Invalid target unit type")
        attack_unit_session = session.get("attack_units")
        if not attack_unit_session:
            return error(
                400,
                "Attack session expired. Please start again.",
            )
        try:
            attack_units = Units.rebuild_from_dict(attack_unit_session)
        except Exception:
            return error(
                400,
                "Attack session expired. Please start again.",
            )

        return _resolve_special_attack(attack_units, eId, target)


@wars_bp.route("/warResult", methods=["GET"])
@login_required
def warResult():
    import logging

    logger = logging.getLogger(__name__)
    logger.debug("Entering warResult")
    attack_unit_session = session.get("attack_units", None)
    logger.debug("attack_units present in session: %s", bool(attack_unit_session))
    if attack_unit_session is None:
        # If no attack units are set in session, render a neutral war result
        # page indicating there is no winner.
        logger.debug("Rendering neutral warResult page (no attack_units)")
        return render_template(
            "warResult.html",
            winner=None,
            win_condition=None,
            defender_result={"nation_name": ""},
            attacker_result={"nation_name": ""},
        )
    try:
        attacker = Units.rebuild_from_dict(attack_unit_session)
    except Exception:
        logger.exception("Failed to rebuild Units from session")
        session.pop("attack_units", None)
        session.pop("war_domain", None)
        return error(
            400,
            "Attack session expired. Please start again.",
        )
    eId = session.get("enemy_id")
    if eId is None:
        session.pop("attack_units", None)
        session.pop("war_domain", None)
        return error(400, "No enemy selected. Please start again.")
    with get_request_cursor() as db:
        db.execute("SELECT username FROM users WHERE id=(%s)", (session["user_id"],))
        row = db.fetchone()
        attacker_name = row[0] if row else "Unknown"
        db.execute("SELECT username FROM users WHERE id=(%s)", (eId,))
        row = db.fetchone()
        defender_name = row[0] if row else "Unknown"
        attacker_result = {"nation_name": attacker_name}
        defender_result = {"nation_name": defender_name}
        win_condition = None
        winner = None
        result = session.get("from_wartarget", None)
        if result is None:
            # Determine what the defender is actually defending with: their
            # saved `/defense` composition if they've set one, otherwise the
            # top-3-owned-by-quantity auto-pick (legacy behaviour).
            from attack_scripts.war_orchestrator import resolve_defender_composition

            war_domain = session.get("war_domain")
            defenselst, defenseunits = resolve_defender_composition(eId, war_domain)

            defender = Units(eId, dict(defenseunits), selected_units_list=defenselst)
            prev_attacker = dict(attacker.selected_units)
            db.execute(
                (
                    "SELECT id, war_type FROM wars "
                    "WHERE ((attacker=%s AND defender=%s) "
                    "OR (attacker=%s AND defender=%s)) "
                    "AND peace_date IS NULL"
                ),
                (
                    attacker.user_id,
                    defender.user_id,
                    defender.user_id,
                    attacker.user_id,
                ),
            )
            war_rows = db.fetchall()
            if not war_rows:
                return error(500, "Something went wrong")
            war_id_for_guard, war_type = war_rows[-1]

            # The defender fields its whole standing army (supply was removed;
            # only action points limit attacks). With nothing combat-capable
            # left in this domain, a Citizen Army fights instead and bleeds
            # the attacker.
            from wars import supply as war_supply

            fielded_units = {u: max(0, int(q or 0)) for u, q in defenseunits.items()}
            defender.selected_units = fielded_units
            prev_defender = dict(fielded_units)
            citizen_pct = None
            # Citizen army only defends on ground combat against land invasions.
            # Air and naval attacks do not fight ground citizen militias (fikusmikus suggestion).
            if (war_domain == "ground" or war_domain is None) and sum(fielded_units.values()) == 0:
                pop_total, prov_count = war_supply.get_population_and_provinces(
                    db, eId
                )
                citizen_pct = war_supply.citizen_army_pct(pop_total, prov_count)

            # FIXED 2026-09-23: found live while auditing wars/ during the
            # account cross-contamination investigation -- unrelated bug,
            # real replay/double-resolution race. attack_units/enemy_id/
            # war_domain live in the client-side signed session cookie
            # (this app has no server-side session store -- confirmed no
            # SESSION_TYPE/Flask-Session config), so session.pop()'ing them
            # at the end of this GET route does NOT stop a second,
            # concurrent request carrying the SAME still-valid stale cookie
            # (double-click, browser back+resubmit, two tabs) from also
            # reading the identical attack_units and re-entering this
            # branch. Military.fight() -> persist_fight_results() applies
            # casualties AND, if morale drops to 0, a full war-ending
            # resource transfer from loser to winner -- via its OWN
            # independent connection that commits immediately, with no
            # lock and no per-attack idempotency token. A replayed request
            # could apply a second, spurious round of casualties/looting
            # for a single attack the player only meant to submit once.
            #
            # There's no existing per-attack nonce to key an idempotency
            # check on. wars.last_visited looked like a reusable timestamp
            # for a one-shot debounce gate, but it's a `real` (single-
            # precision float) column -- accurate to ~7 significant digits,
            # too coarse to represent a current Unix timestamp (~10 digits)
            # precisely enough for a sub-second comparison, confirmed
            # empirically (an intended 1-second-window check behaved
            # unpredictably due to rounding, not an actual locking
            # problem). Added migrations/0081 for a dedicated
            # last_attack_resolved_at DOUBLE PRECISION column instead of
            # reusing/altering last_visited's existing informational use.
            # A WHERE-guarded UPDATE against that column only succeeds once
            # inside a 1-second window for this war; Postgres serializes
            # concurrent UPDATEs to the same row (the second blocks, then
            # re-evaluates its WHERE against the just-committed fresh
            # value), so a genuine race is rejected here, before any
            # combat resolution or casualties are ever applied. Legitimate
            # sequential attacks (which need multiple full page
            # round-trips through warChoose/warAmount first) are far
            # enough apart not to collide with this window.
            if not _claim_attack_slot(db, war_id_for_guard):
                session.pop("attack_units", None)
                session.pop("enemy_id", None)
                session.pop("war_domain", None)
                return error(
                    400,
                    "This attack was already resolved. Please start a new attack.",
                )
            from wars.action_points import (
                get_war_combat_status,
                reset_entrenchment_on_ground_attack,
                consume_intel_on_attack,
            )
            combat_status = get_war_combat_status(db, war_id_for_guard, session["user_id"])
            defender_entrench = combat_status.get("enemy_entrench", 0)
            attacker_intel = combat_status.get("my_intel", 0)

            # FIXED 2026-09-26: commit the guard before fighting. Military.fight()
            # -> persist_fight_results() updates this same wars row (morale) on
            # its own connection; leaving the guard's row lock uncommitted here
            # made that UPDATE wait on this request until the 30s statement
            # timeout, so every battle 500'd ("An error occurred during the
            # battle"). Committing still rejects replays: a concurrent request's
            # guard UPDATE re-reads the committed timestamp and matches nothing.
            db.connection.commit()
            try:
                if citizen_pct is not None:
                    winner, win_condition, attack_effects = Military.fight(
                        attacker,
                        defender,
                        citizen_army_pct=citizen_pct,
                        entrenchment_level=defender_entrench,
                        attacker_intel=attacker_intel,
                        domain=war_domain,
                    )
                else:
                    winner, win_condition, attack_effects = Military.fight(
                        attacker,
                        defender,
                        entrenchment_level=defender_entrench,
                        attacker_intel=attacker_intel,
                        domain=war_domain,
                    )
            except Exception:
                rollback_db_cursor(db)
                logger.exception(
                    "Military.fight() crashed for attacker=%s defender=%s",
                    attacker.user_id,
                    eId,
                )
                session.pop("attack_units", None)
                session.pop("enemy_id", None)
                session.pop("war_domain", None)
                return error(
                    500, "An error occurred during the battle. Please try again."
                )
            _remember_last_attack(
                war_id_for_guard, {"domain": war_domain, "units": prev_attacker}
            )
            # Reset entrenchment if we launched our own ground attack
            is_ground_attack = war_domain == "ground" or (
                war_domain is None
                and any(
                    u in Military.UNIT_DOMAINS["ground"]
                    for u in getattr(attacker, "selected_units_list", [])
                )
            )
            if is_ground_attack:
                reset_entrenchment_on_ground_attack(db, war_id_for_guard, session["user_id"])

            # Every attack consumes 25 intel (floor 0)
            consume_intel_on_attack(db, war_id_for_guard, session["user_id"])
            citizen_losses = getattr(attacker, "_citizen_army_losses", None)
            if citizen_pct is not None:
                defender_result["citizen_army"] = {
                    "pct": round(citizen_pct * 100, 1),
                    "losses": {
                        u: q for u, q in (citizen_losses or {}).items() if q > 0
                    },
                }
            if war_type:
                attack_effects = list(attack_effects)
                if war_type == "Raze":
                    attack_effects[0] = attack_effects[0] * 10
                elif war_type == "Loot":
                    attack_effects[0] = attack_effects[0] * 0.2
                    # Treasury loot is a ground raid; air and naval wins cannot seize it.
                    if winner == attacker.user_id and is_ground_attack:
                        # Independent connection so loot survives request rollback
                        # if a later step (infra damage, template render) raises.
                        from database import get_db_connection as _loot_gdc
                        loot = 0
                        with _loot_gdc() as _loot_conn:
                            _loot_cur = _loot_conn.cursor()
                            _loot_cur.execute(
                                "SELECT gold FROM stats WHERE id=(%s)",
                                (defender.user_id,),
                            )
                            fetched = _loot_cur.fetchone()
                            available_resource = 0
                            if fetched and fetched[0] is not None:
                                try:
                                    available_resource = float(fetched[0])
                                except Exception:
                                    available_resource = 0
                            # Bot nations refill their treasury, so raiding them
                            # pays far less per hit than raiding a player
                            # (and wars with them freeze the refill, see
                            # app_core/bots/service.py).
                            _loot_cur.execute(
                                "SELECT auth_type FROM users WHERE id=(%s)",
                                (defender.user_id,),
                            )
                            _auth_row = _loot_cur.fetchone()
                            from app_core.bots import BOT_AUTH_TYPE

                            loot_frac = (
                                BOT_LOOT_FRACTION
                                if _auth_row and _auth_row[0] == BOT_AUTH_TYPE
                                else 0.1
                            )
                            max_loot = int(math.floor(max(0, available_resource * loot_frac)))
                            if max_loot < 0:
                                max_loot = 0
                            loot = random.randint(0, max_loot)
                            if loot > 0:
                                # Attacker gets only what the defender actually lost.
                                loot = ledger.take_gold(_loot_cur, defender.user_id, loot)
                                ledger.credit_gold(_loot_cur, attacker.user_id, loot)
                        attacker_result["loot"] = {"money": loot}
                elif war_type == "Sustained":
                    pass
                else:
                    return error(400, "Something went wrong")
            else:
                return error(500, "Something went wrong")

            # Best-effort infra damage — failures here must NOT undo the fight
            # results (morale/loot/casualties) which now commit independently.
            infra_damage_effects = {}
            random_province = None
            try:
                db.execute(
                    "SELECT id FROM provinces WHERE userId=(%s) ORDER BY id ASC",
                    (defender.user_id,),
                )
                province_id_fetch = db.fetchall()
                # Only a winning attacker razes anything; every building type in
                # the hit province is a valid target and the war type caps how
                # much of the province one attack can level.
                if len(province_id_fetch) > 0 and winner == attacker.user_id:
                    random_province = province_id_fetch[
                        random.randint(0, len(province_id_fetch) - 1)
                    ][0]
                    province_buildings = Nation.get_province_buildings(random_province)
                    destroy_frac = {"Raze": 0.25, "Sustained": 0.08, "Loot": 0.03}.get(
                        war_type, 0.08
                    )
                    infra_damage_effects = Military.infrastructure_damage(
                        attack_effects[0],
                        province_buildings,
                        random_province,
                        destroy_frac,
                    )
            except Exception:
                rollback_db_cursor(db)
                logger.exception(
                    "infra_damage step failed for defender=%s (fight result already committed)",
                    defender.user_id,
                )
            defender_result["infra_damage"] = infra_damage_effects

            # Battle aftermath (wars/aftermath.py):
            # civilian deaths in the attacked province on a won ground/bomber attack,
            # and a won bomber attack also hitting the defender's soldiers/tanks.
            # Own connection, best effort -- must never undo the already-committed fight results.
            aftermath = None
            try:
                from database import get_db_connection as _am_gdc
                from wars import aftermath as war_aftermath

                a_fight_losses = getattr(attacker, "_fight_losses", None) or {}
                surviving_attackers = {
                    u: max(0, int(q or 0) - int(a_fight_losses.get(u, 0) or 0))
                    for u, q in prev_attacker.items()
                }
                with _am_gdc() as _am_conn:
                    _am_cur = _am_conn.cursor()
                    aftermath = war_aftermath.apply_battle_aftermath(
                        _am_cur,
                        attacker.user_id,
                        defender.user_id,
                        winner == attacker.user_id,
                        war_domain,
                        surviving_attackers,
                        win_condition,
                        province_id=random_province,
                    )
                    _am_conn.commit()
            except Exception:
                logger.exception(
                    "battle aftermath failed attacker=%s defender=%s",
                    attacker.user_id,
                    defender.user_id,
                )
            defender_result["aftermath"] = aftermath
            if winner == defender.user_id:
                winner = defender_name
            else:
                winner = attacker_name
            defender_loss = {}
            attacker_loss = {}
            defender_initial = {}
            defender_remaining = {}
            attacker_initial = {}
            attacker_remaining = {}
            # Real losses come from the casualty pairs Military.fight()
            # applied (selected_units is never mutated by the fight, so the
            # old "initial - remaining" diff always showed 0 losses).
            d_losses = getattr(defender, "_fight_losses", None) or {}
            a_losses = getattr(attacker, "_fight_losses", None) or {}
            for unit in defender.selected_units_list:
                d_init = prev_defender.get(unit, 0)
                d_lost = min(d_init, int(d_losses.get(unit, 0)))
                defender_initial[unit] = d_init
                defender_remaining[unit] = d_init - d_lost
                defender_loss[unit] = d_lost
            for unit in attacker.selected_units_list:
                a_init = prev_attacker.get(unit, 0)
                a_lost = min(a_init, int(a_losses.get(unit, 0)))
                attacker_initial[unit] = a_init
                attacker_remaining[unit] = a_init - a_lost
                attacker_loss[unit] = a_lost
            defender_result["unit_loss"] = defender_loss
            defender_result["initial_units"] = defender_initial
            defender_result["remaining_units"] = defender_remaining
            attacker_result["unit_loss"] = attacker_loss
            attacker_result["initial_units"] = attacker_initial
            attacker_result["remaining_units"] = attacker_remaining
        else:
            defender_result["unit_loss"] = result[0]
            defender_result["infra_damage"] = result[1]
            attacker_result["unit_loss"] = dict(attacker.selected_units)
            session.pop("from_wartarget", None)
        
        if result is None:
            attacker.save(db_cursor=db)
            defender.save(db_cursor=db)
        else:
            attacker.save(db_cursor=db)

        # In-game notification via news table for both defender and attacker so defenders
        # can see battle history and know what happened when attacked (joshmd suggestion).
        try:
            domain_name = (session.get("war_domain") or "ground").title()
            d_loss_summary = ", ".join(
                f"{q} {u.replace('_', ' ')}"
                for u, q in (defender_result.get("unit_loss") or {}).items()
                if q and q > 0
            ) or "none"
            a_loss_summary = ", ".join(
                f"{q} {u.replace('_', ' ')}"
                for u, q in (attacker_result.get("unit_loss") or {}).items()
                if q and q > 0
            ) or "none"

            if winner == defender_name:
                outcome_def = f"Victory! You successfully repelled the attack ({win_condition})."
                outcome_att = f"Defeat. The defender repelled your assault ({win_condition})."
            else:
                outcome_def = f"Defeat! The attacker broke your lines ({win_condition})."
                outcome_att = f"Victory! You won the battle ({win_condition})."

            def_news = (
                f"⚔️ BATTLE REPORT: {attacker_name} launched a {domain_name} assault on your nation! "
                f"{outcome_def} Your casualties: {d_loss_summary}. Enemy casualties: {a_loss_summary}."
            )
            att_news = (
                f"⚔️ BATTLE REPORT: Your {domain_name} assault on {defender_name} resolved. "
                f"{outcome_att} Your casualties: {a_loss_summary}. Enemy casualties: {d_loss_summary}."
            )
            am = defender_result.get("aftermath") or {}
            if am.get("civilian_deaths"):
                d = f"{int(am['civilian_deaths']):,}"
                prov = am.get("province_name")
                loc = f" in {prov}" if prov else ""
                def_news += f" {d} civilians were killed{loc}."
                att_news += f" {d} enemy civilians were killed{loc}."
            if am.get("bomber_ground_losses"):
                g = ", ".join(
                    f"{q:,} {u}" for u, q in am["bomber_ground_losses"].items()
                )
                def_news += f" Bombers also destroyed {g} on the ground."
                att_news += f" Your bombers also destroyed {g} on the ground."
            looted = int((attacker_result.get("loot") or {}).get("money") or 0)
            if looted > 0:
                att_news += f" You looted {looted:,} gold."
                def_news += f" They looted {looted:,} gold."
            db.execute("INSERT INTO news (destination_id, message) VALUES (%s, %s)", (eId, def_news))
            db.execute("INSERT INTO news (destination_id, message) VALUES (%s, %s)", (attacker.user_id, att_news))
        except Exception as e:
            logger.warning("Failed to record battle news: %s", e)

    session.pop("attack_units", None)
    session.pop("enemy_id", None)
    session.pop("war_domain", None)
    try:
        from app_core.discord_notify import notify_war_result

        notify_war_result(
            attacker_name=attacker_name,
            defender_name=defender_name,
            winner=str(winner),
            win_condition=win_condition,
        )
    except Exception:
        pass
    return render_template(
        "warResult.html",
        winner=winner,
        win_condition=win_condition,
        defender_result=defender_result,
        attacker_result=attacker_result,
        repeat_attack=_repeat_attack_ctx(attacker.war_id),
    )


@wars_bp.route("/declare_war", methods=["POST"])
@login_required
def declare_war():
    WAR_TYPES = ["Raze", "Sustained", "Loot"]
    defender_raw = request.form.get("defender")
    war_message = request.form.get("description")
    war_type = request.form.get("warType")
    if not defender_raw:
        return error(400, "Missing defender")
    try:
        defender_id = int(defender_raw)
    except (TypeError, ValueError):
        return error(400, "Invalid defender id")
    if war_type not in WAR_TYPES:
        return error(400, "Invalid war type")
    try:
        with get_request_cursor() as db:
            import logging

            logger = logging.getLogger(__name__)
            attacker = Economy(int(session.get("user_id")))
            defender = Economy(defender_id)
            logger.debug(
                "declare_war: attacker=%s defender=%s", attacker.id, defender.id
            )
            if attacker.id == defender.id:
                return error(400, "Can't declare war on yourself")
            if is_untargetable(db, defender.id):
                return error(403, UNTARGETABLE_MSG)

            # FIXED 2026-09-23: found live while auditing wars/ during the
            # account cross-contamination investigation -- unrelated bug,
            # real duplicate-war race. Unlike establish_coalition's similar
            # SELECT-then-INSERT check (protected by a real DB UNIQUE
            # constraint), `wars` has no constraint on (attacker, defender)
            # at all -- two concurrent declare_war calls for the same pair
            # (in either attacker/defender order) could both pass the
            # "not already at war" check below before either commits,
            # creating two simultaneous active war rows between the same
            # two nations. That doubles the attacker's total
            # attacker_supplies/attacker_morale pool for the ground-war
            # flow (warChoose/warAmount), and a peace offer accepted on one
            # war row would leave the other one silently still active.
            # Locked on both nation ids (LEAST/GREATEST so it serializes
            # regardless of which side calls first) to close the race.
            lo_id, hi_id = min(attacker.id, defender.id), max(attacker.id, defender.id)
            db.execute("SELECT pg_advisory_xact_lock(%s, %s)", (lo_id, hi_id))

            # Vacation mode: no declaring while on vacation, no declaring on a
            # vacationer. FOR SHARE pairs with enable_vacation's FOR UPDATE so
            # a nation can't go on vacation mid-declaration.
            if is_on_vacation(db, attacker.id, lock=True):
                return error(403, ON_VACATION_ATTACKER_MSG)
            if is_on_vacation(db, defender.id, lock=True):
                return error(403, ON_VACATION_DEFENDER_MSG)

            # Treaties check: Prevent war if an active Non-Aggression pact exists
            db.execute(
                """
                SELECT id FROM nation_treaties 
                WHERE status = 'active' AND treaty_type IN ('non_aggression', 'alliance') 
                AND ((sender_id = %s AND recipient_id = %s) OR (sender_id = %s AND recipient_id = %s))
                """, 
                (attacker.id, defender.id, defender.id, attacker.id)
            )
            if db.fetchone():
                return error(403, "You cannot declare war on a nation you have an active Non-Aggression Pact with!")
            logger.debug("declare_war: checking existing wars")
            db.execute(
                (
                    "SELECT id FROM wars "
                    "WHERE ((attacker=%s AND defender=%s) "
                    "OR (attacker=%s AND defender=%s)) "
                    "AND peace_date IS NULL"
                ),
                (attacker.id, defender.id, defender.id, attacker.id),
            )
            logger.debug(
                "declare_war: after select, db.closed=%s",
                getattr(db, "closed", "unknown"),
            )
            if db.fetchone():
                return error(400, "You're already in a war with this country!")
            from wars.war_range import get_user_war_strength, in_war_range, format_war_range_error

            attacker_strength = get_user_war_strength(db, attacker.id)
            defender_strength = get_user_war_strength(db, defender.id)
            logger.debug(
                "declare_war: attacker_strength=%s defender_strength=%s",
                attacker_strength,
                defender_strength,
            )
            if not in_war_range(attacker_strength, defender_strength):
                return error(400, format_war_range_error(attacker_strength))
            # Truce (3 days) only locks out the aggressor of the last war, so a
            # defender can always hit back (hit-and-run fix, 2026-10-24).
            # War rules overhaul: the defender also gets a (shorter) cooldown
            # so it can't immediately strike back (wars/rules.py).
            db.execute(
                (
                    "SELECT peace_date, attacker, defender, origin FROM wars "
                    "WHERE peace_date IS NOT NULL "
                    "AND ((attacker=%s AND defender=%s) OR (attacker=%s AND defender=%s)) "
                    "ORDER BY peace_date DESC LIMIT 1"
                ),
                (attacker.id, defender.id, defender.id, attacker.id),
            )
            last_peace = db.fetchone()
            if last_peace and last_peace[0]:
                lock = war_rules.post_war_lock_seconds(
                    attacker.id, last_peace[1], last_peace[2], last_peace[3]
                )
                if (last_peace[0] + lock) > time.time():
                    return error(
                        403,
                        "You can't declare war because truce has not expired!"
                        if lock == war_rules.TRUCE_SECONDS
                        else "You can't attack again so soon after your last war "
                        "with this nation ended.",
                    )
            start_dates = time.time()
            db.execute(
                (
                    "INSERT INTO wars (attacker, defender, "
                    "war_type, agressor_message, start_date, "
                    "last_visited) VALUES (%s, %s, %s, %s, %s, %s) "
                    "RETURNING id"
                ),
                (
                    attacker.id,
                    defender.id,
                    war_type,
                    war_message,
                    start_dates,
                    start_dates,
                ),
            )
            new_war_row = db.fetchone()
            new_war_id = new_war_row[0] if new_war_row else None
            db.execute("SELECT username FROM users WHERE id=(%s)", (attacker.id,))
            attacker_row = db.fetchone()
            attacker_name = (
                attacker_row[0] if attacker_row else f"Nation {attacker.id}"
            )
            db.execute("SELECT username FROM users WHERE id=(%s)", (defender.id,))
            defender_row = db.fetchone()
            defender_name = (
                defender_row[0] if defender_row else f"Nation {defender.id}"
            )
            # Insert news directly using current cursor (avoid nested DB contexts)
            attacker_news = f"{attacker_name} declared war!"
            db.execute(
                "INSERT INTO news(destination_id, message) VALUES (%s, %s)",
                (defender.id, attacker_news),
            )
            log_event(
                db, "war",
                f"Conflict erupts! {attacker_name} has declared war on {defender_name}.",
                actor_id=attacker.id, target_id=defender.id,
            )

            # Notify active Mutual Defense partners of the defender - they can
            # join this war as a second, independent attacker against the
            # aggressor via /wars/<war_id>/join_ally (see join_war_as_ally()).
            if new_war_id is not None:
                db.execute(
                    """
                    SELECT DISTINCT CASE WHEN sender_id = %s THEN recipient_id ELSE sender_id END
                    FROM nation_treaties
                    WHERE status = 'active' AND treaty_type IN ('mutual_defense', 'alliance')
                    AND (sender_id = %s OR recipient_id = %s)
                    """,
                    (defender.id, defender.id, defender.id),
                )
                for (ally_id,) in db.fetchall():
                    db.execute(
                        "INSERT INTO news(destination_id, message) VALUES (%s, %s)",
                        (
                            ally_id,
                            f"Your Mutual Defense partner {defender_name} is under attack "
                            f"from {attacker_name}! Visit /wars to join the fight.",
                        ),
                    )
    except Exception as e:
        import logging

        logger = logging.getLogger(__name__)
        logger.error("Error in declare_war: %s", e)
        tb = traceback.format_exc()
        logger.error(tb)
        # Return a safe error message (traceback logged only)
        return error(500, f"Could not declare war; exception: {str(e)}")
    return redirect("/wars")


def _ally_join_block(db, ally_id, aggressor_id):
    """Why `ally_id` can't join a war against `aggressor_id` as an ally, as
    (status, message), or None when it can. Shared by join_war_as_ally() and
    the "Wars You Can Join" list so the list never offers a war that the
    join would refuse.

    * War range: MDP joins respect it (no unlimited range). This also covers
      the aggressor's allies countering a joined ally: that ally's join row
      has the aggressor as its defender, so they come through here and can
      only counter allies inside their range.
    * Truce: a nation that fought any war ending in the last TRUCE_SECONDS
      can't jump into another war as an ally.
    """
    from wars.war_range import (
        get_user_war_strength,
        in_war_range,
        format_war_range_error,
    )

    ally_strength = get_user_war_strength(db, ally_id)
    if not in_war_range(ally_strength, get_user_war_strength(db, aggressor_id)):
        return 400, format_war_range_error(ally_strength)
    db.execute(
        "SELECT 1 FROM wars WHERE peace_date IS NOT NULL AND peace_date > %s "
        "AND (attacker=%s OR defender=%s) LIMIT 1",
        (time.time() - war_rules.TRUCE_SECONDS, ally_id, ally_id),
    )
    if db.fetchone():
        return 403, "You can't join a war while you're in an active truce."
    return None


@wars_bp.route("/wars/<int:war_id>/join_ally", methods=["POST"])
@login_required
@no_vacation
def join_war_as_ally(war_id):
    """A Mutual Defense partner of a war's defender joins as a second,
    independent 1v1 war against the original attacker - not a true multi-
    nation war (the `wars` table is strictly attacker/defender), just a
    second war row reusing declare_war's guards minus the province-count
    gate (this is solidarity, not an unprovoked declaration)."""
    ally_id = int(session.get("user_id"))
    try:
        with get_request_cursor() as db:
            db.execute(
                "SELECT attacker, defender FROM wars WHERE id=%s AND peace_date IS NULL",
                (war_id,),
            )
            row = db.fetchone()
            if not row:
                return error(404, "That war doesn't exist or has already ended.")
            original_attacker_id, original_defender_id = row

            if ally_id in (original_attacker_id, original_defender_id):
                return error(400, "You're already a combatant in this war.")

            # Serialize on the same nation-pair lock declare_war uses, then
            # re-check the war: two quick clicks (or a join racing a peace
            # accept) must not both pass the "not already at war" check below
            # and open duplicate war rows against the same aggressor.
            lo_id = min(ally_id, original_attacker_id)
            hi_id = max(ally_id, original_attacker_id)
            db.execute("SELECT pg_advisory_xact_lock(%s, %s)", (lo_id, hi_id))
            db.execute(
                "SELECT 1 FROM wars WHERE id=%s AND peace_date IS NULL", (war_id,)
            )
            if not db.fetchone():
                return error(404, "That war doesn't exist or has already ended.")

            db.execute(
                """
                SELECT id FROM nation_treaties
                WHERE status = 'active' AND treaty_type IN ('mutual_defense', 'alliance')
                AND ((sender_id = %s AND recipient_id = %s) OR (sender_id = %s AND recipient_id = %s))
                """,
                (ally_id, original_defender_id, original_defender_id, ally_id),
            )
            if not db.fetchone():
                return error(403, "You don't have an active Mutual Defense pact with that nation.")

            # Same guards as declare_war, minus the province-count gate.
            db.execute(
                """
                SELECT id FROM nation_treaties
                WHERE status = 'active' AND treaty_type IN ('non_aggression', 'alliance')
                AND ((sender_id = %s AND recipient_id = %s) OR (sender_id = %s AND recipient_id = %s))
                """,
                (ally_id, original_attacker_id, original_attacker_id, ally_id),
            )
            if db.fetchone():
                return error(403, "You cannot join this war - you have an active Non-Aggression Pact with the aggressor!")

            db.execute(
                "SELECT id FROM wars WHERE ((attacker=%s AND defender=%s) "
                "OR (attacker=%s AND defender=%s)) AND peace_date IS NULL",
                (ally_id, original_attacker_id, original_attacker_id, ally_id),
            )
            if db.fetchone():
                return error(400, "You're already at war with this nation!")

            block = _ally_join_block(db, ally_id, original_attacker_id)
            if block:
                return error(*block)

            db.execute("SELECT username FROM users WHERE id=(%s)", (ally_id,))
            ally_row = db.fetchone()
            ally_name = ally_row[0] if ally_row else f"Nation {ally_id}"
            db.execute("SELECT username FROM users WHERE id=(%s)", (original_attacker_id,))
            aggressor_row = db.fetchone()
            aggressor_name = aggressor_row[0] if aggressor_row else f"Nation {original_attacker_id}"

            start_dates = time.time()
            # origin='mdp_join': a counter-attack, not an offensive war.
            db.execute(
                "INSERT INTO wars (attacker, defender, war_type, agressor_message, "
                "start_date, last_visited, origin, parent_war_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    ally_id, original_attacker_id, "Sustained",
                    f"{ally_name} joins the fight in defense of their ally!",
                    start_dates, start_dates, war_rules.WAR_ORIGIN_MDP_JOIN, war_id,
                ),
            )
            db.execute(
                "INSERT INTO news(destination_id, message) VALUES (%s, %s)",
                (original_attacker_id, f"{ally_name} has joined the war against you in defense of their ally!"),
            )
            log_event(
                db, "ally_join",
                f"{ally_name} joined the war against {aggressor_name} in defense of their Mutual Defense partner.",
                actor_id=ally_id, target_id=original_attacker_id,
            )
    except Exception as e:
        import logging

        logging.getLogger(__name__).error("Error in join_war_as_ally: %s\n%s", e, traceback.format_exc())
        return error(500, f"Could not join this war; exception: {str(e)}")
    return redirect("/wars")


@wars_bp.route("/defense", methods=["GET", "POST"])
@login_required
def defense():
    """Retired page. Every attack declares a Ground/Naval/Air domain and the
    defender automatically fields that domain's three unit types
    (attack_scripts.war_orchestrator.resolve_defender_composition), so a saved
    3-unit "defense" selection changed nothing. The page and its buttons were
    removed rather than leaving a control that does nothing; old bookmarks
    land on the Wars page."""
    return redirect("/wars")


@wars_bp.route("/wars", methods=["GET", "POST"])
@login_required
def wars():
    cId = session["user_id"]
    if request.method == "GET":
        normal_units = Military.get_military(cId)
        special_units = Military.get_special(cId)
        units = normal_units.copy()
        units.update(special_units)
        current_defense = Military.get_defense(cId)
        with get_request_cursor() as db:
            db.execute("SELECT username FROM users WHERE id=(%s)", (cId,))
            country_row = db.fetchone()
            yourCountry = country_row[0] if country_row else "Unknown"
            try:
                db.execute(
                    (
                        "SELECT id, defender, attacker "
                        "FROM wars WHERE (attacker=%s "
                        "OR defender=%s) "
                        "AND peace_date IS NULL"
                    ),
                    (cId, cId),
                )
                war_attacker_defender_ids = db.fetchall()
                war_info = {}

                if war_attacker_defender_ids:
                    # OPTIMIZATION: batch fetch war and user data to reduce queries
                    war_ids = [w[0] for w in war_attacker_defender_ids]
                    all_user_ids = set()
                    for _, defender, attacker in war_attacker_defender_ids:
                        all_user_ids.add(defender)
                        all_user_ids.add(attacker)

                    # Fetch all war details at once
                    war_placeholders = ",".join(["%s"] * len(war_ids))
                    db.execute(
                        (
                            "SELECT id, attacker_morale, defender_morale, start_date "
                            "FROM wars WHERE id IN (" + war_placeholders + ")"
                        ),
                        tuple(war_ids),
                    )
                    war_details = {row[0]: row[1:] for row in db.fetchall()}

                    # Newest declaration first (weekly vote 10-16), not by
                    # enemy score. start_date can be NULL on very old wars.
                    war_attacker_defender_ids = sorted(
                        war_attacker_defender_ids,
                        key=lambda w: (
                            str((war_details.get(w[0]) or (None, None, None))[2] or ""),
                            w[0],
                        ),
                        reverse=True,
                    )

                    # Your branch action points per war, so you don't have to
                    # open every card to see if you can act.
                    my_ap = {}
                    try:
                        from wars.action_points import war_combat_columns_exist

                        if war_combat_columns_exist(db):
                            db.execute(
                                "SELECT id, attacker, attacker_ground_ap, "
                                "attacker_air_ap, attacker_naval_ap, "
                                "defender_ground_ap, defender_air_ap, "
                                "defender_naval_ap FROM wars WHERE id IN ("
                                + war_placeholders + ")",
                                tuple(war_ids),
                            )
                            for r in db.fetchall():
                                mine = r[2:5] if r[1] == cId else r[5:8]
                                my_ap[r[0]] = {
                                    "ground": mine[0], "air": mine[1], "naval": mine[2],
                                }
                    except Exception:
                        rollback_db_cursor(db)
                        my_ap = {}

                    # Fetch all usernames AND flags at once
                    user_placeholders = ",".join(["%s"] * len(all_user_ids))
                    db.execute(
                        (
                            "SELECT id, username, flag FROM users "
                            "WHERE id IN (" + user_placeholders + ")"
                        ),
                        tuple(all_user_ids),
                    )
                    user_data = {
                        row[0]: {"name": row[1], "flag": row[2] or "default_flag.jpg"}
                        for row in db.fetchall()
                    }

                    from app_core.game_ticks.war_expiry import format_war_auto_end

                    for war_id, defender, attacker in war_attacker_defender_ids:
                        attacker_info = {}
                        defender_info = {}

                        att_data = user_data.get(
                            attacker, {"name": "Unknown", "flag": "default_flag.jpg"}
                        )
                        def_data = user_data.get(
                            defender, {"name": "Unknown", "flag": "default_flag.jpg"}
                        )

                        attacker_info["name"] = att_data["name"]
                        attacker_info["id"] = attacker
                        attacker_info["flag"] = att_data["flag"]

                        details = war_details.get(war_id, (100, 100, None))
                        attacker_info["morale"] = details[0]

                        defender_info["name"] = def_data["name"]
                        defender_info["id"] = defender
                        defender_info["flag"] = def_data["flag"]
                        defender_info["morale"] = details[1]

                        start_d = details[2] if len(details) > 2 else None
                        auto_end_text = format_war_auto_end(start_d)

                        war_info[war_id] = {
                            "att": attacker_info,
                            "def": defender_info,
                            "auto_end_text": auto_end_text,
                            "my_ap": my_ap.get(war_id),
                        }
            except Exception:
                rollback_db_cursor(db)
                war_attacker_defender_ids = []
                war_info = {}
            try:
                db.execute(
                    (
                        "SELECT COUNT(attacker) FROM wars WHERE (defender=%s "
                        "OR attacker=%s) AND peace_date IS NULL"
                    ),
                    (cId, cId),
                )
                wars_row = db.fetchone()
                warsCount = wars_row[0] if wars_row else 0
            except Exception:
                rollback_db_cursor(db)
                warsCount = 0

            joinable_wars = []
            try:
                db.execute(
                    """
                    SELECT DISTINCT w.id, ua.username, ud.username, w.attacker
                    FROM wars w
                    JOIN nation_treaties nt ON nt.status='active' AND nt.treaty_type IN ('mutual_defense', 'alliance')
                        AND ((nt.sender_id = w.defender AND nt.recipient_id = %s)
                          OR (nt.recipient_id = w.defender AND nt.sender_id = %s))
                    JOIN users ua ON ua.id = w.attacker
                    JOIN users ud ON ud.id = w.defender
                    WHERE w.peace_date IS NULL
                      AND w.attacker != %s AND w.defender != %s
                      AND NOT EXISTS (
                          SELECT 1 FROM wars w2 WHERE w2.peace_date IS NULL
                          AND ((w2.attacker=%s AND w2.defender=w.attacker) OR (w2.attacker=w.attacker AND w2.defender=%s))
                      )
                    """,
                    (cId, cId, cId, cId, cId, cId),
                )
                # Ended wars are already excluded above; hide the ones the
                # join would refuse (war range, active truce) too.
                joinable_wars = [
                    jw for jw in db.fetchall()
                    if _ally_join_block(db, cId, jw[3]) is None
                ]
            except Exception:
                rollback_db_cursor(db)
                joinable_wars = []

            # Every other ongoing war, so players can spectate (Silent, 2026-10-04).
            world_wars = []
            try:
                db.execute(
                    """
                    SELECT w.id, w.attacker, ua.username, w.attacker_morale,
                           w.defender, ud.username, w.defender_morale
                    FROM wars w
                    JOIN users ua ON ua.id = w.attacker
                    JOIN users ud ON ud.id = w.defender
                    WHERE w.peace_date IS NULL
                      AND w.attacker != %s AND w.defender != %s
                    ORDER BY w.id DESC
                    LIMIT 100
                    """,
                    (cId, cId),
                )
                world_wars = [
                    {
                        "id": r[0],
                        "att": {"id": r[1], "name": r[2], "morale": r[3]},
                        "def": {"id": r[4], "name": r[5], "morale": r[6]},
                    }
                    for r in db.fetchall()
                ]
            except Exception:
                rollback_db_cursor(db)
                world_wars = []
        template = "wars_v2.html" if is_theme_v2_enabled("wars") else "wars.html"
        return render_template(
            template,
            units=units,
            warsCount=warsCount,
            war_info=war_info,
            yourCountry=yourCountry,
            current_defense=current_defense,
            joinable_wars=joinable_wars,
            world_wars=world_wars,
        )


@wars_bp.route("/find_targets", methods=["GET", "POST"])
@login_required
def find_targets():
    cId = session["user_id"]
    if request.method == "GET":
        from wars.war_range import get_user_war_strength, war_range_bounds, in_war_range

        with get_request_cursor() as db:
            user_strength = get_user_war_strength(db, cId)
            min_strength, max_strength = war_range_bounds(user_strength)

            query = """
                SELECT
                    u.id,
                    u.username,
                    u.flag,
                    COALESCE(p.provinces_count, 0) AS provinces_count,
                    COALESCE(p.province_population, 0) AS population,
                    COALESCE(p.province_population, 0) / 1000.0 AS strength
                FROM users u
                LEFT JOIN LATERAL (
                    SELECT
                        COUNT(id) AS provinces_count,
                        COALESCE(SUM(population), 0) AS province_population
                    FROM provinces
                    WHERE userid = u.id
                ) p ON true
                WHERE u.id != %s
                  AND NOT COALESCE(u.untargetable, FALSE)
                  AND COALESCE(p.province_population, 0) / 1000.0 BETWEEN %s AND %s
                -- AI nations first, so every player always sees their bot targets
                ORDER BY (u.auth_type = 'bot') DESC, u.username
                LIMIT 50
            """
            db.execute(query, (cId, min_strength, max_strength))
            targets = db.fetchall()

        targets_list = []
        for target in targets:
            tid, tname, tflag, tprovinces, tpop, tstrength = target
            tflag = tflag or "default_flag.jpg"
            targets_list.append(
                {
                    "id": tid,
                    "username": tname,
                    "flag": tflag,
                    "provinces": tprovinces,
                    "strength": float(tstrength),
                }
            )

        # Handle filtering
        search = request.args.get("search", "").strip()
        sort = request.args.get("sort", "strength")
        sortway = request.args.get("sortway", "desc")

        if search:
            targets_list = [
                t for t in targets_list if search.lower() in (t["username"] or "").lower()
            ]

        if sort == "strength":
            rev = sortway == "desc"
            targets_list.sort(key=lambda x: x["strength"], reverse=rev)
        elif sort == "provinces":
            rev = sortway == "desc"
            targets_list.sort(key=lambda x: x["provinces"], reverse=rev)
        elif sort == "username":
            rev = sortway == "desc"
            targets_list.sort(key=lambda x: x["username"].lower(), reverse=rev)

        # take the top 20 after filtering/sorting
        targets_list = targets_list[:20]

        template = "find_targets_v2.html" if is_theme_v2_enabled("find_targets") else "find_targets.html"
        return render_template(
            template,
            targets=targets_list,
            user_strength=user_strength,
            min_strength=min_strength,
            max_strength=max_strength,
        )
    # POST - find a target by id or username and redirect
    defender_raw = request.form.get("defender")
    if not defender_raw:
        return error(400, "Missing defender")
    defender_id = None
    try:
        defender_id = int(defender_raw)
    except (TypeError, ValueError):
        with get_request_cursor() as db:
            db.execute("SELECT id FROM users WHERE username=%s", (defender_raw,))
            row = db.fetchone()
            if row:
                defender_id = row[0]
    if not defender_id:
        return error(404, "Country not found")
    return redirect(f"/country/id={defender_id}")


@wars_bp.route("/nuclear_strike", methods=["POST"])
@login_required
@no_vacation
def nuclear_strike():
    """Entry point from a country page: find the active war with that nation
    and open the nuclear strike planner (the strike itself is a two-step
    confirm there; see wars/nuclear.py for the rules)."""
    attacker_id = session["user_id"]
    try:
        target_id = int(request.form.get("target_id"))
    except (TypeError, ValueError):
        return error(400, "Invalid payload")
    if attacker_id == target_id:
        return error(400, "You cannot nuke yourself!")
    if request.form.get("weapon_type", "nuke") != "nuke":
        return error(
            400,
            "ICBMs are launched from a war's Attack page (Special Attack). "
            "Only nukes use the nuclear strike planner.",
        )
    with get_request_cursor() as db:
        db.execute(
            "SELECT id FROM wars WHERE peace_date IS NULL AND "
            "((attacker=%s AND defender=%s) OR (attacker=%s AND defender=%s)) "
            "ORDER BY id DESC LIMIT 1",
            (attacker_id, target_id, target_id, attacker_id),
        )
        row = db.fetchone()
    if not row:
        return error(403, "You are not at war with this nation.")
    return redirect(f"/nuclear_strike/{row[0]}")


def _nuke_template():
    return "nuclear_strike.html"


@wars_bp.route("/nuclear_strike/<int:war_id>", methods=["GET"])
@login_required
def nuclear_strike_plan(war_id):
    """Step 0: pick a province (shows the blast preview for each)."""
    from wars.nuclear import plan_strike, StrikeError

    attacker_id = session["user_id"]
    with get_request_cursor() as db:
        try:
            plan = plan_strike(db, attacker_id, war_id)
        except StrikeError as exc:
            return error(exc.status, str(exc))
    from app_core import nuke_rework

    return render_template(
        _nuke_template(), step="plan", plan=plan, salvo_on=nuke_rework.enabled(attacker_id)
    )


@wars_bp.route("/nuclear_strike/<int:war_id>/review", methods=["POST"])
@login_required
@no_vacation
def nuclear_strike_review(war_id):
    """Step 1: show exactly what this launch will do and what it costs."""
    import secrets
    from wars.nuclear import plan_strike, StrikeError

    attacker_id = session["user_id"]
    try:
        province_id = int(request.form.get("province_id"))
    except (TypeError, ValueError):
        return error(400, "Pick a province to target.")
    with get_request_cursor() as db:
        try:
            plan = plan_strike(db, attacker_id, war_id, province_id)
        except StrikeError as exc:
            return error(exc.status, str(exc))
    if plan["blocked"]:
        return error(400, plan["blocked"])
    token = secrets.token_urlsafe(16)
    session["nuke_confirm"] = {
        "token": token,
        "war_id": war_id,
        "province_id": province_id,
        "ts": time.time(),
    }
    return render_template(_nuke_template(), step="confirm", plan=plan, token=token)


@wars_bp.route("/nuclear_strike/<int:war_id>/launch", methods=["POST"])
@login_required
@no_vacation
def nuclear_strike_launch(war_id):
    """Step 2: the actual launch. Needs the one-time token from the review
    page (so a stray POST or a replayed form can't fire a nuke)."""
    from wars.nuclear import execute_strike, StrikeError

    attacker_id = session["user_id"]
    pending = session.pop("nuke_confirm", None)
    try:
        province_id = int(request.form.get("province_id"))
    except (TypeError, ValueError):
        return error(400, "Invalid payload")
    if (
        not pending
        or request.form.get("token") != pending.get("token")
        or pending.get("war_id") != war_id
        or pending.get("province_id") != province_id
        or time.time() - float(pending.get("ts") or 0) > 600
    ):
        return error(
            400,
            "This launch confirmation expired or was already used. "
            "Please review the strike again.",
        )
    if request.form.get("confirm_launch") != "yes":
        return error(400, "Tick the confirmation box to launch.")
    with get_request_cursor() as db:
        try:
            result = execute_strike(db, attacker_id, war_id, province_id)
        except StrikeError as exc:
            rollback_db_cursor(db)
            return error(exc.status, str(exc))
        # Commit before dropping caches so no request re-caches the
        # pre-strike influence in between.
        db.connection.commit()
    try:
        from database import invalidate_user_cache

        invalidate_user_cache(attacker_id)
        invalidate_user_cache(result["enemy_id"])
    except Exception:
        pass
    return render_template(_nuke_template(), step="result", result=result)

@wars_bp.route("/nuclear_strike/<int:war_id>/salvo/review", methods=["POST"])
@login_required
@no_vacation
def nuclear_salvo_review(war_id):
    """Fire All, step 1 (flag nuke_rework): preview targets and the one flat influence cost."""
    import secrets
    from app_core import nuke_rework
    from wars.nuclear import plan_strike, StrikeError
    from wars.nuclear_salvo import pick_targets, salvo_cost

    attacker_id = session["user_id"]
    if not nuke_rework.enabled(attacker_id):
        return error(404, "Page not found")
    with get_request_cursor() as db:
        try:
            plan = plan_strike(db, attacker_id, war_id)
        except StrikeError as exc:
            return error(exc.status, str(exc))
    if plan["blocked"]:
        return error(400, plan["blocked"])
    targets = pick_targets(plan["provinces"], plan["nukes"])
    token = secrets.token_urlsafe(16)
    session["nuke_salvo_confirm"] = {"token": token, "war_id": war_id, "ts": time.time()}
    return {
        "token": token,
        "warheads": len(targets),
        "spared": max(0, plan["nukes"] - len(targets)),
        "targets": [{"id": p["id"], "name": p["name"], "population": p["population"]} for p in targets],
        "cost": salvo_cost(plan["influence"], plan["is_retaliation"]),
        "is_retaliation": plan["is_retaliation"],
        "enemy_name": plan["enemy_name"],
    }


@wars_bp.route("/nuclear_strike/<int:war_id>/salvo/launch", methods=["POST"])
@login_required
@no_vacation
def nuclear_salvo_launch(war_id):
    """Fire All, step 2: needs the one-time token from the review (no stray/replayed launches)."""
    from app_core import nuke_rework
    from wars.nuclear import StrikeError
    from wars.nuclear_salvo import execute_salvo

    attacker_id = session["user_id"]
    if not nuke_rework.enabled(attacker_id):
        return error(404, "Page not found")
    pending = session.pop("nuke_salvo_confirm", None)
    if (
        not pending
        or request.form.get("token") != pending.get("token")
        or pending.get("war_id") != war_id
        or time.time() - float(pending.get("ts") or 0) > 600
    ):
        return error(400, "This launch confirmation expired or was already used. Please review again.")
    if request.form.get("confirm_launch") != "yes":
        return error(400, "Tick the confirmation box to launch.")
    with get_request_cursor() as db:
        try:
            result = execute_salvo(db, attacker_id, war_id)
        except StrikeError as exc:
            rollback_db_cursor(db)
            return error(exc.status, str(exc))
        db.connection.commit()
    try:
        from database import invalidate_user_cache

        invalidate_user_cache(attacker_id)
        invalidate_user_cache(result["enemy_id"])
    except Exception:
        pass
    result.pop("results", None)
    return result


@wars_bp.route("/strategic_airstrike", methods=["POST"])
@login_required
@no_vacation
def strategic_airstrike():
    attacker_id = session["user_id"]
    try:
        target_id = int(request.form.get("target_id"))
        strike_target = request.form.get("strike_target")
        bombers_count = int(request.form.get("bombers_count"))
    except (TypeError, ValueError):
        return error(400, "Invalid payload")

    if attacker_id == target_id:
        return error(400, "You cannot bomb yourself!")

    if strike_target not in ["silo", "nuclear_testing_facility"]:
        return error(400, "Invalid target")

    if bombers_count <= 0:
        return error(400, "Must send at least 1 bomber.")

    # Temporary pause (flag pause_missile_launches). Strategic airstrikes only hit nuke
    # infrastructure, so they are paused together with the missiles: otherwise they
    # could be used to disarm opponents who cannot answer during the pause.
    from app_core import missile_pause

    if missile_pause.paused(attacker_id):
        return error(403, missile_pause.MESSAGE)

    # Flag strategic_airstrike_limits (ships OFF, wars/airstrike_limits.py): air action
    # points per strike, a cap on the share of silos one strike destroys, and a higher
    # damage bar for destroying the Nuclear Testing Facility tech.
    from wars import airstrike_limits

    limits_on = airstrike_limits.enabled(attacker_id)

    with get_request_cursor() as db:
        # FIXED 2026-09-23: same race class already fixed in drone_strike/
        # cruise_missile_strike on 2026-09-13, and the same underlying bug
        # as nuclear_strike above -- the bombers-quantity read below and
        # the UPDATE decrementing lost_bombers have no lock between them.
        # Most of the time lost_bombers is well under the attacker's
        # stock, so this doesn't reach user_military's CHECK
        # (quantity >= 0) constraint at all -- but when the defender's
        # fighters shoot down the full batch sent (lost_bombers ==
        # quantity), two concurrent strikes hit exactly the same crash
        # confirmed for nuclear_strike: the second racer's UPDATE blocks,
        # re-evaluates against the now-lower committed value, goes
        # negative, and raises an unhandled CheckViolation instead of a
        # clean rejection. Locked per-attacker, matching the established
        # pattern for every other strike route in this file.
        db.execute("SELECT pg_advisory_xact_lock(%s)", (attacker_id,))

        # Require an active war with the target before allowing a strike
        db.execute(
            (
                "SELECT id FROM wars "
                "WHERE ((attacker=%s AND defender=%s) "
                "OR (attacker=%s AND defender=%s)) "
                "AND peace_date IS NULL"
            ),
            (attacker_id, target_id, target_id, attacker_id),
        )
        war_row = db.fetchone()
        if not war_row:
            return error(403, "You are not at war with this nation.")
        active_war_id = war_row[0]

        # Check attacker bombers
        db.execute(
            """
            SELECT um.quantity, ud.unit_id
            FROM user_military um
            JOIN unit_dictionary ud ON um.unit_id = ud.unit_id
            WHERE um.user_id = %s AND ud.name = 'bombers'
            """,
            (attacker_id,)
        )
        row = db.fetchone()
        if not row or row[0] < bombers_count:
            return error(400, "You don't have enough bombers!")
        bombers_unit_id = row[1]

        if limits_on:
            # Same air action points as a drone strike. Charged only after every
            # check that can refuse the strike, so a refused strike costs nothing.
            from wars.action_points import spend_action_points

            ok_ap, ap_err = spend_action_points(
                db,
                active_war_id,
                attacker_id,
                "air",
                airstrike_limits.STRATEGIC_AIRSTRIKE_AP_COST,
            )
            if not ok_ap:
                return error(400, ap_err)

        # Get defender fighters
        db.execute(
            """
            SELECT um.quantity, ud.unit_id 
            FROM user_military um
            JOIN unit_dictionary ud ON um.unit_id = ud.unit_id
            WHERE um.user_id = %s AND ud.name = 'fighters'
            """,
            (target_id,)
        )
        def_row = db.fetchone()
        defender_fighters = def_row[0] if def_row else 0
        fighters_unit_id = def_row[1] if def_row else None

        import random
        # Interception Logic with RNG
        # Fighters have a random effectiveness multiplier (0.5x to 1.5x)
        fighter_effectiveness = random.uniform(0.5, 1.5)
        intercept_capacity = int(defender_fighters * fighter_effectiveness)
        
        lost_bombers = min(bombers_count, intercept_capacity)
        surviving_bombers = bombers_count - lost_bombers
        
        # Defenders lose some fighters in the dogfight (10% to 40% of engaged fighters)
        engaged_fighters = min(defender_fighters, bombers_count)
        casualty_rate = random.uniform(0.1, 0.4)
        lost_fighters = int(engaged_fighters * casualty_rate)

        # Update attacker bombers
        # The attacker sends `bombers_count`. The surviving ones return. We only deduct `lost_bombers`.
        db.execute(
            "UPDATE user_military SET quantity = quantity - %s WHERE user_id = %s AND unit_id = %s",
            (lost_bombers, attacker_id, bombers_unit_id)
        )

        # Update defender fighters
        if lost_fighters > 0 and fighters_unit_id:
            db.execute(
                "UPDATE user_military SET quantity = quantity - %s WHERE user_id = %s AND unit_id = %s",
                (lost_fighters, target_id, fighters_unit_id)
            )

        damage_report = ""

        if surviving_bombers > 0:
            # Bombing payload damage is randomized (0.7x to 1.3x)
            bombing_power = surviving_bombers * random.uniform(0.7, 1.3)
            
            if strike_target == "silo":
                silo_power = bombing_power
                if limits_on:
                    db.execute(
                        "SELECT COALESCE(SUM(ub.quantity), 0) FROM user_buildings ub "
                        "JOIN building_dictionary bd ON bd.building_id = ub.building_id "
                        "WHERE ub.user_id = %s AND bd.name = 'silos'",
                        (target_id,),
                    )
                    silo_power = airstrike_limits.silo_damage_points(
                        int(db.fetchone()[0] or 0), bombing_power
                    )
                # 15 damage points needed to destroy 1 silo
                destroyed_silos, had_silos = apply_building_damage(
                    db, target_id, "silos", silo_power, 15
                )
                if destroyed_silos > 0:
                    damage_report = f"destroyed {destroyed_silos} Missile Silo(s)"
                elif had_silos:
                    damage_report = "dropped their payload but failed to penetrate the silo's reinforced armor due to poor accuracy or glancing hits"
                else:
                    damage_report = "found no silos to destroy"
            
            elif strike_target == "nuclear_testing_facility":
                # 50 damage points needed to destroy the tech
                db.execute(
                    "SELECT ut.tech_id FROM user_tech ut JOIN tech_dictionary td ON ut.tech_id = td.tech_id WHERE ut.user_id = %s AND td.name = 'nuclear_testing_facility' AND ut.is_unlocked = TRUE",
                    (target_id,)
                )
                t_row = db.fetchone()
                if t_row:
                    if bombing_power >= airstrike_limits.tech_threshold(limits_on):
                        tech_id = t_row[0]
                        db.execute(
                            "UPDATE user_tech SET is_unlocked = FALSE WHERE user_id = %s AND tech_id = %s",
                            (target_id, tech_id)
                        )
                        damage_report = "landed direct hits and completely destroyed their Nuclear Testing Facility!"
                    else:
                        damage_report = "dropped their payloads but failed to deal enough concentrated damage to destroy the massive Nuclear Testing Facility"
                else:
                    damage_report = "found no operational facility"
        else:
            damage_report = "were completely wiped out by defending fighters before reaching the target"

        # News
        db.execute("SELECT username FROM users WHERE id=%s", (attacker_id,))
        attacker_row = db.fetchone()
        attacker_name = attacker_row[0] if attacker_row else "Unknown"
        
        db.execute("SELECT username FROM users WHERE id=%s", (target_id,))
        target_row = db.fetchone()
        target_name = target_row[0] if target_row else "Unknown"

        attacker_news = f"Your strategic airstrike on {target_name} ({strike_target.replace('_', ' ').title()}) had {surviving_bombers} bombers penetrate the airspace. You lost {lost_bombers} bombers. Result: {damage_report}."
        defender_news = f"{attacker_name} launched an airstrike against your {strike_target.replace('_', ' ').title()}! Your fighters shot down {lost_bombers} bombers (losing {lost_fighters} fighters). Result: The enemy {damage_report}."

        db.execute(
            "INSERT INTO news (destination_id, message) VALUES (%s, %s)",
            (attacker_id, f"AIRSTRIKE RESULT: {attacker_news}")
        )
        db.execute(
            "INSERT INTO news (destination_id, message) VALUES (%s, %s)",
            (target_id, f"🚨 UNDER ATTACK: {defender_news}")
        )

    return redirect(f"/country/id={target_id}")


# kamikaze_drones/cruise_missiles strike targets: military (silo) plus the
# economic buildings Kaiser's suggestion asked for ("damaging the enemy
# economy" with swarms), not just military infrastructure like
# strategic_airstrike above. "silo" maps to the building_dictionary row
# 'silos', same as strategic_airstrike's own convention; everything else
# maps 1:1.
STRIKE_TARGET_BUILDINGS = {
    # Military
    "silo": "silos",
    # Factories
    "steel_mills": "steel_mills",
    "component_factories": "component_factories",
    "aluminium_refineries": "aluminium_refineries",
    "oil_refineries": "oil_refineries",
    # Mines & resources
    "farms": "farms",
    "pumpjacks": "pumpjacks",
    "coal_mines": "coal_mines",
    "bauxite_mines": "bauxite_mines",
    "copper_mines": "copper_mines",
    "uranium_mines": "uranium_mines",
    "lead_mines": "lead_mines",
    "iron_mines": "iron_mines",
    "lumber_mills": "lumber_mills",
    "silver_mines": "silver_mines",
    "diamond_mines": "diamond_mines",
    "bullion_mines": "bullion_mines",
    "fisheries": "fisheries",
}
STRIKE_TARGET_LABELS = {
    "silo": "Missile Silos",
    "steel_mills": "Steel Mills",
    "component_factories": "Component Factories",
    "aluminium_refineries": "Aluminium Refineries",
    "oil_refineries": "Oil Refineries",
    "farms": "Farms",
    "pumpjacks": "Pumpjacks",
    "coal_mines": "Coal Mines",
    "bauxite_mines": "Bauxite Mines",
    "copper_mines": "Copper Mines",
    "uranium_mines": "Uranium Mines",
    "lead_mines": "Lead Mines",
    "iron_mines": "Iron Mines",
    "lumber_mills": "Lumber Mills",
    "silver_mines": "Silver Mines",
    "diamond_mines": "Diamond Mines",
    "bullion_mines": "Bullion Mines",
    "fisheries": "Fisheries",
}
STRIKE_TARGET_GROUPS = {
    "Military": ["silo"],
    "Factories": [
        "steel_mills",
        "component_factories",
        "aluminium_refineries",
        "oil_refineries",
    ],
    "Mines & resources": [
        "farms",
        "pumpjacks",
        "coal_mines",
        "bauxite_mines",
        "copper_mines",
        "uranium_mines",
        "lead_mines",
        "iron_mines",
        "lumber_mills",
        "silver_mines",
        "diamond_mines",
        "bullion_mines",
        "fisheries",
    ],
}


# "population" is the one strike target that isn't a building: it hits the
# enemy's most populous province instead (wars/service.apply_population_strike).
# Share of that province killed per drone hit / per cruise missile, capped
# per strike so one big launch can't empty a province.
POPULATION_TARGET = "population"
POPULATION_TARGET_LABEL = "Population Centres"
POP_KILL_PER_DRONE_HIT = 0.0002
POP_KILL_PER_MISSILE = 0.003
POP_KILL_CAP_PER_STRIKE = 0.02


def _valid_strike_target(strike_target):
    return strike_target == POPULATION_TARGET or strike_target in STRIKE_TARGET_BUILDINGS


def _population_report(result):
    if not result:
        return "found no population to hit"
    name, deaths, happiness_lost = result
    if deaths <= 0:
        return f"hit {name} but caused no casualties"
    return f"killed {deaths:,} people in {name} (-{happiness_lost} happiness)"


def _target_has_building(db, target_id, strike_target):
    if strike_target == POPULATION_TARGET:
        db.execute(
            "SELECT 1 FROM provinces WHERE userid = %s AND COALESCE(population, 0) > 0 LIMIT 1",
            (target_id,),
        )
        return db.fetchone() is not None
    db.execute(
        "SELECT COALESCE(SUM(ub.quantity), 0) FROM user_buildings ub "
        "JOIN building_dictionary bd ON bd.building_id = ub.building_id "
        "WHERE ub.user_id = %s AND bd.name = %s",
        (target_id, STRIKE_TARGET_BUILDINGS[strike_target]),
    )
    return int(db.fetchone()[0] or 0) > 0


# Damage points needed to destroy 1 of the target building. Silos are
# reinforced military infrastructure (matches strategic_airstrike's existing
# 15); ordinary economic buildings are softer (10 for factories, 6 for smaller buildings).
STRIKE_TARGET_THRESHOLDS = {
    "silo": 15,
    "steel_mills": 10,
    "component_factories": 10,
    "aluminium_refineries": 10,
    "oil_refineries": 10,
    "farms": 6,
    "pumpjacks": 6,
    "coal_mines": 6,
    "bauxite_mines": 6,
    "copper_mines": 6,
    "uranium_mines": 6,
    "lead_mines": 6,
    "iron_mines": 6,
    "lumber_mills": 6,
    "silver_mines": 6,
    "diamond_mines": 6,
    "bullion_mines": 6,
    "fisheries": 6,
}


def _require_active_war(db, attacker_id, target_id):
    db.execute(
        (
            "SELECT id FROM wars "
            "WHERE ((attacker=%s AND defender=%s) "
            "OR (attacker=%s AND defender=%s)) "
            "AND peace_date IS NULL"
        ),
        (attacker_id, target_id, target_id, attacker_id),
    )
    row = db.fetchone()
    return row[0] if row else None


def _spend_gasoline(db, user_id, amount):
    """Returns True if the user had enough gasoline and it was deducted.

    Both current callers already hold a pg_advisory_xact_lock(attacker_id)
    for the whole request (see drone_strike/cruise_missile_strike), but the
    deduction below is also made atomic/self-guarding on its own -- defense
    in depth for any future caller that forgets the lock, matching the
    give_resource()-style `WHERE quantity >= amount` pattern used safely
    elsewhere in the app. Previously this UPDATE had no such guard at all
    (not even a GREATEST(0, ...) floor), so it could drive gasoline negative
    if ever called unlocked.
    """
    try:
        ledger.spend_resources(db, user_id, {"gasoline": amount})
        return True
    except ledger.InsufficientFunds:
        return False


def _strike_news(db, attacker_id, target_id, attacker_msg, defender_msg):
    db.execute("SELECT username FROM users WHERE id=%s", (attacker_id,))
    row = db.fetchone()
    attacker_name = row[0] if row else "Unknown"
    db.execute("SELECT username FROM users WHERE id=%s", (target_id,))
    row = db.fetchone()
    target_name = row[0] if row else "Unknown"
    db.execute(
        "INSERT INTO news (destination_id, message) VALUES (%s, %s)",
        (attacker_id, attacker_msg.format(target_name=target_name)),
    )
    db.execute(
        "INSERT INTO news (destination_id, message) VALUES (%s, %s)",
        (target_id, defender_msg.format(attacker_name=attacker_name)),
    )


@wars_bp.route("/drone_strike", methods=["POST"])
@login_required
@no_vacation
def drone_strike():
    """Launch kamikaze_drones (stockpile-backed, see
    app_core/game_ticks/unit_production.py + app_core/military/services.py)
    at a target building. Weak alone -- meant to be launched in swarms;
    Kaiser's Discord suggestion (#suggestions "add kamikaze drones",
    2026-08-25)."""
    attacker_id = session["user_id"]
    try:
        target_id = int(request.form.get("target_id"))
        strike_target = request.form.get("strike_target")
        drones_count = int(request.form.get("drones_count"))
    except (TypeError, ValueError):
        return error(400, "Invalid payload")

    if attacker_id == target_id:
        return error(400, "You cannot strike yourself!")
    if not _valid_strike_target(strike_target):
        return error(400, "Invalid target")
    if drones_count <= 0:
        return error(400, "Must launch at least 1 drone.")

    with get_request_cursor() as db:
        # Serializes this attacker's strike launches (same pattern as
        # action_loop.py's build_structure / app_core/military/services.py).
        # Found 2026-09-13: neither the drone-count check below nor
        # _spend_gasoline's deduction has any WHERE-guarded/atomic floor --
        # _spend_gasoline's UPDATE has no `AND quantity >= amount` at all,
        # and the drone-quantity UPDATE right after it is the same shape.
        # Without this lock, two concurrent launches both pass their reads
        # before either commits and both proceed to the (unconditional)
        # combat resolution below -- doubling real, irreversible damage to
        # the target (building destruction, soldiers killed) from a single
        # drone/gasoline payment, not just an economy exploit against the
        # attacker's own account.
        db.execute("SELECT pg_advisory_xact_lock(%s)", (attacker_id,))

        active_war_id = _require_active_war(db, attacker_id, target_id)
        if not active_war_id:
            return error(403, "You are not at war with this nation.")

        # JOB C1: drone strike costs 2 air AP
        from wars.action_points import spend_action_points
        ok_ap, ap_err = spend_action_points(db, active_war_id, attacker_id, "air", 2)
        if not ok_ap:
            return error(400, ap_err)

        if not _target_has_building(db, target_id, strike_target):
            return error(
                400,
                f"They have no {STRIKE_TARGET_LABELS.get(strike_target, POPULATION_TARGET_LABEL)} to hit. Pick another target.",
            )

        db.execute(
            """
            SELECT um.quantity, ud.unit_id
            FROM user_military um
            JOIN unit_dictionary ud ON um.unit_id = ud.unit_id
            WHERE um.user_id = %s AND ud.name = 'kamikaze_drones'
            """,
            (attacker_id,),
        )
        row = db.fetchone()
        if not row or row[0] < drones_count:
            return error(400, "You don't have enough kamikaze drones!")
        unit_id = row[1]

        fuel_cost = variables.UNIT_LAUNCH_FUEL_COST["kamikaze_drones"] * drones_count
        if not _spend_gasoline(db, attacker_id, fuel_cost):
            return error(400, f"Not enough gasoline (need {fuel_cost})")

        # Kamikaze drones are one-way -- the full launched count is consumed
        # regardless of whether they're intercepted, unlike bombers which
        # return home if they survive.
        db.execute(
            "UPDATE user_military SET quantity = quantity - %s WHERE user_id = %s AND unit_id = %s",
            (drones_count, attacker_id, unit_id),
        )

        # Interception: SAM batteries + defending fighters + apaches
        db.execute(
            """
            SELECT COALESCE(SUM(um.quantity), 0)
            FROM user_military um
            JOIN unit_dictionary ud ON um.unit_id = ud.unit_id
            WHERE um.user_id = %s AND ud.name IN ('fighters', 'apaches')
            """,
            (target_id,),
        )
        defender_interceptors = int(db.fetchone()[0] or 0)

        db.execute(
            """
            SELECT COALESCE(SUM(um.quantity), 0)
            FROM user_military um
            JOIN unit_dictionary ud ON um.unit_id = ud.unit_id
            WHERE um.user_id = %s AND ud.name = 'sam_batteries'
            """,
            (target_id,),
        )
        sam_count = int(db.fetchone()[0] or 0)
        from wars.air_defense import calculate_sam_interception
        sam_intercept_pct = calculate_sam_interception(sam_count, 'kamikaze_drones')

        sam_intercepted = min(drones_count, int(drones_count * sam_intercept_pct))
        remaining_after_sam = drones_count - sam_intercepted
        # Iron Dome (migration 0104) engages whatever got past the SAMs.
        from app_core.military.iron_dome import roll_intercepts

        dome_intercepted = roll_intercepts(db, target_id, remaining_after_sam, "kamikaze_drones")
        sam_intercepted += dome_intercepted
        remaining_after_sam -= dome_intercepted

        intercept_effectiveness = random.uniform(0.5, 1.5)
        fighter_intercepted = min(remaining_after_sam, int(defender_interceptors * intercept_effectiveness))
        
        intercepted = sam_intercepted + fighter_intercepted
        surviving_drones = drones_count - intercepted

        hits = int(surviving_drones * random.uniform(0.5, 0.9))
        damage_points = hits * 2

        pop_result = None
        if strike_target == POPULATION_TARGET:
            destroyed, had_target = 0, True
            if hits > 0:
                pop_result = apply_population_strike(
                    db, target_id,
                    min(POP_KILL_CAP_PER_STRIKE, hits * POP_KILL_PER_DRONE_HIT),
                )
        else:
            destroyed, had_target = apply_building_damage(
                db, target_id, STRIKE_TARGET_BUILDINGS[strike_target],
                damage_points, STRIKE_TARGET_THRESHOLDS[strike_target],
                limits=strike_building_cap.limits_for(
                    db, attacker_id, target_id, STRIKE_TARGET_BUILDINGS[strike_target],
                    "kamikaze_drones", drones_count,
                ),
            )

        soldiers_lost = 0
        if hits > 0 and random.random() < 0.10:
            db.execute(
                """
                SELECT um.quantity, ud.unit_id
                FROM user_military um
                JOIN unit_dictionary ud ON um.unit_id = ud.unit_id
                WHERE um.user_id = %s AND ud.name = 'soldiers'
                """,
                (target_id,),
            )
            s_row = db.fetchone()
            if s_row and s_row[0] > 0:
                soldiers_lost = min(int(s_row[0]), hits)
                db.execute(
                    "UPDATE user_military SET quantity = quantity - %s WHERE user_id = %s AND unit_id = %s",
                    (soldiers_lost, target_id, s_row[1]),
                )

        if strike_target == POPULATION_TARGET:
            damage_report = (
                _population_report(pop_result) if hits > 0
                else "failed to inflict meaningful damage"
            )
        elif not had_target:
            damage_report = f"found no {strike_target.replace('_', ' ')} to destroy"
        elif destroyed > 0:
            damage_report = f"destroyed {destroyed} {strike_target.replace('_', ' ')}"
        else:
            damage_report = "failed to inflict meaningful damage"
        if soldiers_lost:
            damage_report += f" and killed {soldiers_lost} soldiers caught in the open"

        _strike_news(
            db, attacker_id, target_id,
            attacker_msg=(
                f"Your drone swarm on {{target_name}} had {surviving_drones}/{drones_count} "
                f"drones evade interception ({intercepted} shot down). Result: {damage_report}."
            ),
            defender_msg=(
                f"🚨 UNDER ATTACK: {{attacker_name}} launched {drones_count} kamikaze drones at you! "
                f"Your defenses shot down {intercepted}. Result: {damage_report}."
            ),
        )

    return redirect(f"/country/id={target_id}")


@wars_bp.route("/cruise_missile_strike", methods=["POST"])
@login_required
@no_vacation
def cruise_missile_strike():
    """Launch cruise_missiles (stockpile-backed) at a target building.
    Pricier and slower to manufacture than drones, but a guaranteed hit --
    no interception roll, unlike drone_strike above."""
    attacker_id = session["user_id"]
    try:
        target_id = int(request.form.get("target_id"))
        strike_target = request.form.get("strike_target")
        missiles_count = int(request.form.get("missiles_count"))
    except (TypeError, ValueError):
        return error(400, "Invalid payload")

    if attacker_id == target_id:
        return error(400, "You cannot strike yourself!")
    if not _valid_strike_target(strike_target):
        return error(400, "Invalid target")
    if missiles_count <= 0:
        return error(400, "Must launch at least 1 missile.")

    # Temporary pause (flag pause_missile_launches): refuse before any action points,
    # fuel or missiles are spent.
    from app_core import missile_pause

    if missile_pause.paused(attacker_id):
        return error(403, missile_pause.MESSAGE)

    with get_request_cursor() as db:
        # Same race as drone_strike above -- see the comment there.
        db.execute("SELECT pg_advisory_xact_lock(%s)", (attacker_id,))

        active_war_id = _require_active_war(db, attacker_id, target_id)
        if not active_war_id:
            return error(403, "You are not at war with this nation.")

        # JOB C1: cruise missile strike costs 2 naval AP
        from wars.action_points import spend_action_points
        ok_ap, ap_err = spend_action_points(db, active_war_id, attacker_id, "naval", 2)
        if not ok_ap:
            return error(400, ap_err)

        if not _target_has_building(db, target_id, strike_target):
            return error(
                400,
                f"They have no {STRIKE_TARGET_LABELS.get(strike_target, POPULATION_TARGET_LABEL)} to hit. Pick another target.",
            )

        db.execute(
            """
            SELECT um.quantity, ud.unit_id
            FROM user_military um
            JOIN unit_dictionary ud ON um.unit_id = ud.unit_id
            WHERE um.user_id = %s AND ud.name = 'cruise_missiles'
            """,
            (attacker_id,),
        )
        row = db.fetchone()
        if not row or row[0] < missiles_count:
            return error(400, "You don't have enough cruise missiles!")
        unit_id = row[1]

        fuel_cost = variables.UNIT_LAUNCH_FUEL_COST["cruise_missiles"] * missiles_count
        if not _spend_gasoline(db, attacker_id, fuel_cost):
            return error(400, f"Not enough gasoline (need {fuel_cost})")

        db.execute(
            "UPDATE user_military SET quantity = quantity - %s WHERE user_id = %s AND unit_id = %s",
            (missiles_count, attacker_id, unit_id),
        )

        # Iron Dome (migration 0104): average province coverage vs a nationwide strike.
        from app_core.military.iron_dome import roll_intercepts

        missiles_sent = missiles_count  # activation gold is for every missile committed
        dome_intercepted = roll_intercepts(db, target_id, missiles_count, "cruise_missiles")
        missiles_count -= dome_intercepted

        damage_points = missiles_count * 8
        pop_result = None
        if strike_target == POPULATION_TARGET:
            destroyed, had_target = 0, True
            pop_result = apply_population_strike(
                db, target_id,
                min(POP_KILL_CAP_PER_STRIKE, missiles_count * POP_KILL_PER_MISSILE),
            )
        else:
            destroyed, had_target = apply_building_damage(
                db, target_id, STRIKE_TARGET_BUILDINGS[strike_target],
                damage_points, STRIKE_TARGET_THRESHOLDS[strike_target],
                limits=strike_building_cap.limits_for(
                    db, attacker_id, target_id, STRIKE_TARGET_BUILDINGS[strike_target],
                    "cruise_missiles", missiles_sent,
                ),
            )

        if strike_target == POPULATION_TARGET:
            damage_report = _population_report(pop_result)
        elif not had_target:
            damage_report = f"found no {strike_target.replace('_', ' ')} to destroy"
        elif destroyed > 0:
            damage_report = f"destroyed {destroyed} {strike_target.replace('_', ' ')}"
        else:
            damage_report = "landed hits but didn't accumulate enough damage to destroy one"

        _strike_news(
            db, attacker_id, target_id,
            attacker_msg=(
                f"Your {missiles_count} cruise missile(s) struck {{target_name}}"
                + (f" ({dome_intercepted} shot down by Iron Dome)" if dome_intercepted else " unopposed")
                + ". "
                f"Result: {damage_report}."
            ),
            defender_msg=(
                f"🚨 UNDER ATTACK: {{attacker_name}} struck you with {missiles_count} cruise "
                f"missile(s)"
                + (f" (your Iron Domes shot down {dome_intercepted} more)" if dome_intercepted else "")
                + f". Result: {damage_report}."
            ),
        )

    return redirect(f"/country/id={target_id}")
