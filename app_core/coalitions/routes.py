from app_core.visibility import UNTARGETABLE_MSG, blocks_interaction
from .repositories import (
    _require_coalition_member,
    _coalition_id_for_user,
    get_user_role,
    _coalition_members_sql,
    _members_tbl,
    BUILD_SHARE_QUALIFYING_ROLES,
    COALITION_ROLES,
    DEFAULT_ROLE_LABELS,
    INFO_ACCESS_LABELS,
    ROLE_LABEL_MAX_LEN,
    get_coalition_settings,
    is_deposit_protected,
    protected_reserve_after,
    protected_reserves,
    set_deposit_protection,
    get_role_labels,
    role_can_see,
    member_shares_with_coalition,
    can_view_member_revenue,
    is_coalition_embargoed,
    add_coalition_embargo,
    remove_coalition_embargo,
    list_coalition_embargoes,
    list_coalitions_embargoing,
    post_coalition_members_news,
)
from .services import _no_coalition_response

from flask import (
    Response,
    request,
    render_template,
    session,
    redirect,
    flash,
    current_app,
)
from helpers import login_required, login_required_or_crawler_preview, error, empty_state, require_post_origin, get_bulk_influence, is_theme_v2_enabled
from app_core.economy import ledger
import csv
import io
import json
import os
from dotenv import load_dotenv

load_dotenv()
import variables  # noqa: E402
import datetime  # noqa: E402
from database import cache_response, rollback_db_cursor, get_request_cursor, invalidate_view_cache  # noqa: E402
from database import get_coalition_members_table  # noqa: E402
from typing import Optional  # noqa: E402
from influence_formula import influence_subquery_sql  # noqa: E402


def _ledger_bank_frozen(db, user_id):
    """Ledger Lite (flag ledger_bank_blockade): a blockaded nation cannot move bank funds."""
    from app_core.feature_flags import is_on

    if not is_on("ledger_bank_blockade", user_id):
        return None
    from wars.action_points import check_user_blockaded_market

    return check_user_blockaded_market(db, user_id)


RECENT_LOG_LIMIT = 50
FULL_LOG_PAGE_SIZE = 100
CSV_EXPORT_MAX_ROWS = 50_000
BANK_LOG_KINDS = ("bank", "tax")


def _fetch_bank_log(db, coalition_id, kind, only_user_id=None, limit=50, offset=0):
    """Rows of col_bank_transactions for one log.

    kind="bank": real deposits/withdrawals; kind="tax": the hourly alliance
    tax income rows (logged with resource='tax', see game_ticks/taxes.py).
    only_user_id restricts to one member's own rows.
    Row shape: (created_at, username, user_id, actor_username, actor_id,
                direction, resource, amount)
    """
    where = ["cbt.coalition_id = %s"]
    params = [coalition_id]
    where.append("cbt.resource = 'tax'" if kind == "tax" else "cbt.resource <> 'tax'")
    if only_user_id is not None:
        where.append("cbt.user_id = %s")
        params.append(only_user_id)
    params.extend([limit, offset])
    db.execute(
        f"""
        SELECT cbt.created_at, u.username, cbt.user_id,
               a.username, cbt.actor_id,
               cbt.direction, cbt.resource, cbt.amount
        FROM col_bank_transactions cbt
        LEFT JOIN users u ON u.id = cbt.user_id
        LEFT JOIN users a ON a.id = cbt.actor_id
        WHERE {" AND ".join(where)}
        ORDER BY cbt.created_at DESC, cbt.id DESC
        LIMIT %s OFFSET %s
        """,
        tuple(params),
    )
    return db.fetchall()


TAX_LOG_VIEWS = ("daily", "hourly")


def _fetch_tax_rollup(db, coalition_id, limit=50, offset=0):
    """Tax income rolled up per UTC day per member (the tax log's default
    view). The raw hourly rows stay in col_bank_transactions untouched.
    Row shape: (day, username, user_id, total, payments)"""
    db.execute(
        """
        SELECT (cbt.created_at AT TIME ZONE 'UTC')::date AS day,
               u.username, cbt.user_id, SUM(cbt.amount), COUNT(*)
        FROM col_bank_transactions cbt
        LEFT JOIN users u ON u.id = cbt.user_id
        WHERE cbt.coalition_id = %s AND cbt.resource = 'tax'
        GROUP BY day, cbt.user_id, u.username
        ORDER BY day DESC, SUM(cbt.amount) DESC, cbt.user_id
        LIMIT %s OFFSET %s
        """,
        (coalition_id, limit, offset),
    )
    return db.fetchall()


def _tax_log_view():
    view = request.args.get("view", "daily")
    return view if view in TAX_LOG_VIEWS else "daily"


# Route for viewing a coalition's page
def coalition(coalition_id):
    with get_request_cursor() as db:
        cId = session["user_id"]

        # OPTIMIZATION: Single query for basic coalition info + member count + total population
        # Only aggregates provinces for members of THIS coalition (not all users)
        _COALITION_HEADER_SQL = f"""
            SELECT
                c.name, c.type, c.description, c.flag, c.name_changes_used,
                COALESCE(c.tax_rate, 0),
                COUNT(DISTINCT coal.userid) AS members_count,
                COALESCE(SUM(prov.total_pop), 0) AS total_population
            FROM colNames c
            LEFT JOIN {_members_tbl()} coal ON c.id = coal.colid
            LEFT JOIN (
                SELECT p.userid, COALESCE(SUM(p.population), 0) AS total_pop
                FROM provinces p
                WHERE p.userid IN (
                    SELECT cl.userid FROM {_members_tbl()} cl WHERE cl.colid = %s
                )
                GROUP BY p.userid
            ) prov ON coal.userid = prov.userid
            WHERE c.id = %s
            GROUP BY c.id, c.name, c.type, c.description, c.flag,
                     c.name_changes_used, c.tax_rate
        """
        _COALITION_HEADER_NO_TAX_SQL = f"""
            SELECT
                c.name, c.type, c.description, c.flag, c.name_changes_used,
                0,
                COUNT(DISTINCT coal.userid) AS members_count,
                COALESCE(SUM(prov.total_pop), 0) AS total_population
            FROM colNames c
            LEFT JOIN {_members_tbl()} coal ON c.id = coal.colid
            LEFT JOIN (
                SELECT p.userid, COALESCE(SUM(p.population), 0) AS total_pop
                FROM provinces p
                WHERE p.userid IN (
                    SELECT cl.userid FROM {_members_tbl()} cl WHERE cl.colid = %s
                )
                GROUP BY p.userid
            ) prov ON coal.userid = prov.userid
            WHERE c.id = %s
            GROUP BY c.id, c.name, c.type, c.description, c.flag,
                     c.name_changes_used
        """
        result = None
        try:
            db.execute(_COALITION_HEADER_SQL, (coalition_id, coalition_id))
            result = db.fetchone()
        except Exception:
            rollback_db_cursor(db)
            try:
                db.execute(
                    _COALITION_HEADER_NO_TAX_SQL, (coalition_id, coalition_id)
                )
                result = db.fetchone()
            except Exception:
                rollback_db_cursor(db)
                return error(
                    404,
                    "This coalition doesn't exist or could not be loaded.",
                )
        if not result:
            return error(404, "This coalition doesn't exist")
        (
            name,
            colType,
            description,
            flag,
            name_changes_used,
            tax_rate,
            members_count,
            total_population,
        ) = result
        average_population = total_population // members_count if members_count > 0 else 0

        # Calculate coalition statistics (provinces, cities, land)
        stats_result = None
        try:
            db.execute(
                f"""
                SELECT
                    COALESCE(COUNT(p.id), 0) AS total_provinces,
                    COALESCE(SUM(p.citycount), 0) AS total_cities,
                    COALESCE(SUM(p.land), 0) AS total_land
                FROM {_members_tbl()} coal
                LEFT JOIN provinces p ON coal.userid = p.userid
                WHERE coal.colid = %s
                """,
                (coalition_id,),
            )
            stats_result = db.fetchone()
        except Exception:
            rollback_db_cursor(db)
            stats_result = (0, 0, 0)
        coalition_provinces = stats_result[0] if stats_result else 0
        coalition_cities = stats_result[1] if stats_result else 0
        coalition_land = stats_result[2] if stats_result else 0

        # Calculate averages per member
        coalition_avg_provinces = (
            coalition_provinces // members_count if members_count > 0 else 0
        )
        coalition_avg_cities = (
            coalition_cities // members_count if members_count > 0 else 0
        )
        coalition_avg_land = coalition_land // members_count if members_count > 0 else 0

        try:
            db.execute(
                (
                    f"SELECT {_members_tbl()}.userid, users.username "
                    f"FROM {_members_tbl()} "
                    f"INNER JOIN users ON {_members_tbl()}.userid=users.id "
                    f"WHERE {_members_tbl()}.role='leader' "
                    f"AND {_members_tbl()}.colid=%s"
                ),
                (coalition_id,),
            )
            leaders = db.fetchall()
        except (TypeError, AttributeError, IndexError):
            leaders = []

        total_influence = 0
        average_influence = 0
        try:
            # stats table has no influence column; keep list lightweight and avoid bad column reference
            # Uses pre-aggregated subquery to avoid N+1 per-member province count lookups
            # Only aggregates provinces for THIS coalition's members
            try:
                db.execute(
                    f"""
                    SELECT {_members_tbl()}.userid,
                           users.username,
                           {_members_tbl()}.role,
                           0 AS influence,
                           COALESCE(prov.province_count, 0) AS province_count,
                           users.last_active,
                           {_members_tbl()}.joined_at
                    FROM {_members_tbl()}
                    INNER JOIN users ON {_members_tbl()}.userid = users.id
                    LEFT JOIN (
                        SELECT p.userid, COUNT(*) AS province_count
                        FROM provinces p
                        WHERE p.userid IN (
                            SELECT cl.userid FROM {_members_tbl()} cl
                            WHERE cl.colid = %s
                        )
                        GROUP BY p.userid
                    ) prov ON {_members_tbl()}.userid = prov.userid
                    WHERE {_members_tbl()}.colid = %s
                    """,
                    (coalition_id, coalition_id),
                )
                members = db.fetchall()
                influence_by_user = get_bulk_influence([m[0] for m in members])
                members = [
                    (m[0], m[1], m[2], influence_by_user.get(m[0], 0), m[4], m[5], m[6])
                    for m in members
                ]
                total_influence = sum(influence_by_user.values())
                average_influence = total_influence // members_count if members_count > 0 else 0
            except Exception:
                rollback_db_cursor(db)
                db.execute(
                    f"""
                    SELECT {_members_tbl()}.userid,
                           users.username,
                           {_members_tbl()}.role,
                           0 AS influence,
                           COALESCE(prov.province_count, 0) AS province_count,
                           NULL::timestamptz AS last_active,
                           {_members_tbl()}.joined_at
                    FROM {_members_tbl()}
                    INNER JOIN users ON {_members_tbl()}.userid = users.id
                    LEFT JOIN (
                        SELECT p.userid, COUNT(*) AS province_count
                        FROM provinces p
                        WHERE p.userid IN (
                            SELECT cl.userid FROM {_members_tbl()} cl
                            WHERE cl.colid = %s
                        )
                        GROUP BY p.userid
                    ) prov ON {_members_tbl()}.userid = prov.userid
                    WHERE {_members_tbl()}.colid = %s
                    """,
                    (coalition_id, coalition_id),
                )
                members = db.fetchall()
                influence_by_user = get_bulk_influence([m[0] for m in members])
                members = [
                    (m[0], m[1], m[2], influence_by_user.get(m[0], 0), m[4], m[5], m[6])
                    for m in members
                ]
                total_influence = sum(influence_by_user.values())
                average_influence = total_influence // members_count if members_count > 0 else 0
        except Exception:
            members = []

        try:
            db.execute(f"SELECT userid FROM {_members_tbl()} WHERE userid=%s", (cId,))
            userInCol = db.fetchone() is not None
        except (TypeError, AttributeError, IndexError):
            userInCol = False

        try:
            db.execute(
                f"SELECT userid FROM {_members_tbl()} WHERE userid=%s AND colid=%s",
                (cId, coalition_id),
            )
            userInCurCol = db.fetchone() is not None
        except (TypeError, AttributeError, IndexError):
            userInCurCol = False

        try:
            # Determine the user's role for THIS coalition (avoid returning a role from another coalition)
            db.execute(
                f"SELECT role FROM {_members_tbl()} WHERE userid=%s AND colid=%s",
                (cId, coalition_id),
            )
            row = db.fetchone()
            user_role = row[0] if row else None
        except Exception:
            user_role = None

        col_settings = get_coalition_settings(db, coalition_id)
        role_labels = get_role_labels(db, coalition_id)

        # Effective sharing (own explicit choice, else the coalition default)
        # plus whether the member ever made that choice themselves.
        allow_coalition_builds = False
        builds_choice_set = False
        try:
            db.execute(
                "SELECT coalition_builds_choice_set FROM users WHERE id=%s", (cId,)
            )
            row = db.fetchone()
            builds_choice_set = bool(row[0]) if row else False
            allow_coalition_builds = member_shares_with_coalition(db, cId)
        except Exception:
            rollback_db_cursor(db)

        if (
            user_role in ["leader", "deputy_leader", "domestic_minister"]
            and userInCurCol
        ):
            member_roles = {
                "leader": None,
                "deputy_leader": None,
                "domestic_minister": None,
                "banker": None,
                "tax_collector": None,
                "foreign_ambassador": None,
                "general": None,
                "member": None,
            }
            # Fetch pending applications for leaders
            try:
                db.execute(
                    "SELECT a.id, a.userId, u.username, a.message, a.status, a.created_at "
                    "FROM col_applications a JOIN users u ON a.userId = u.id "
                    "WHERE a.colId=%s ORDER BY a.created_at DESC",
                    (coalition_id,),
                )
                pending_applications = db.fetchall()
            except Exception:
                rollback_db_cursor(db)
                pending_applications = []

            # Also include simple /join() requests (requests table) for Invite-Only coalitions
            # so leaders/deputies see applicant usernames in the Leader Panel.
            try:
                db.execute(
                    "SELECT r.reqId, u.username, r.message FROM requests r JOIN users u ON r.reqId = u.id WHERE r.colId=%s ORDER BY r.reqId ASC",
                    (coalition_id,),
                )
                join_reqs = db.fetchall()
                # append to pending_applications in the same tuple-shape used by the template
                for jr in join_reqs:
                    req_id, req_username, req_message = jr
                    # avoid duplicates (user_id already present)
                    if not any(pa[1] == req_id for pa in pending_applications):
                        pending_applications.append(
                            (None, req_id, req_username, req_message, None, None)
                        )
            except Exception:
                rollback_db_cursor(db)

            # Fetch all role counts in ONE query instead of 7 queries
            try:
                db.execute(
                    f"SELECT role, COUNT(userid) FROM {_members_tbl()} WHERE colid=%s GROUP BY role",
                    (coalition_id,),
                )
                role_counts = db.fetchall()
                for role, count in role_counts:
                    if role in member_roles:
                        member_roles[role] = count
            except Exception:
                rollback_db_cursor(db)

        else:
            member_roles = {}
            pending_applications = []
        # Treaties
        if (
            user_role in ["foreign_ambassador", "leader", "deputy_leader"]
            and userInCurCol
        ):
            # Ingoing
            try:
                try:
                    db.execute(
                        "SELECT id FROM treaties WHERE col2_id=(%s) AND status='Pending' ORDER BY id ASC",
                        (coalition_id,),
                    )
                    ingoing_ids = [row[0] for row in db.fetchall()]
                except Exception:
                    ingoing_ids = []

                treaty_rows = []
                # OPTIMIZATION: Batch fetch all treaty data in ONE query instead of N*2 queries
                if ingoing_ids:
                    placeholders = ",".join(["%s"] * len(ingoing_ids))
                    db.execute(
                        f"""SELECT t.id, t.col1_id, t.treaty_name, t.treaty_description, c.name
                            FROM treaties t
                            JOIN colNames c ON t.col1_id = c.id
                            WHERE t.id IN ({placeholders})
                            ORDER BY t.id ASC""",
                        tuple(ingoing_ids),
                    )
                    treaty_rows = db.fetchall()

                ingoing_treaties = build_ingoing_treaties(treaty_rows)
                ingoing_length = len(ingoing_ids)
            except Exception:
                ingoing_treaties = {}
                ingoing_length = 0

            # ACTIVE
            try:
                try:
                    db.execute(
                        "SELECT id FROM treaties WHERE (col2_id=(%s) OR col1_id=(%s)) AND status='Active' ORDER BY id ASC",
                        (coalition_id, coalition_id),
                    )
                    raw_active_ids = db.fetchall()
                except Exception:
                    raw_active_ids = []

                active_treaties = {}
                active_treaties["ids"] = []
                active_treaties["col_ids"] = []
                active_treaties["col_names"] = []
                active_treaties["treaty_names"] = []
                active_treaties["treaty_descriptions"] = []

                # OPTIMIZATION: Batch fetch all active treaty data in ONE query
                if raw_active_ids:
                    active_ids = [i[0] for i in raw_active_ids]
                    placeholders = ",".join(["%s"] * len(active_ids))
                    db.execute(
                        f"""SELECT t.id, t.col1_id, t.col2_id, t.treaty_name, t.treaty_description,
                                   c1.name as col1_name, c2.name as col2_name
                            FROM treaties t
                            JOIN colNames c1 ON t.col1_id = c1.id
                            JOIN colNames c2 ON t.col2_id = c2.id
                            WHERE t.id IN ({placeholders})""",
                        tuple(active_ids),
                    )
                    for row in db.fetchall():
                        (
                            offer_id,
                            col1_id,
                            col2_id,
                            treaty_name,
                            treaty_description,
                            col1_name,
                            col2_name,
                        ) = row
                        active_treaties["ids"].append(offer_id)
                        # Show the OTHER coalition, not the current one
                        # Use a local variable to avoid overwriting the outer coalition_id.
                        # coalition_id arrives as a raw string from the URL (no <int:> converter)
                        # while col1_id/col2_id come back as ints from the DB -- str(...) normalizes
                        # both sides so this comparison isn't silently always-False.
                        if str(col1_id) == str(coalition_id):
                            other_col_id = col2_id
                            other_col_name = col2_name
                        else:
                            other_col_id = col1_id
                            other_col_name = col1_name
                        active_treaties["col_ids"].append(other_col_id)
                        active_treaties["col_names"].append(other_col_name)
                        active_treaties["treaty_names"].append(treaty_name)
                        active_treaties["treaty_descriptions"].append(
                            treaty_description
                        )

                active_length = len(raw_active_ids)
            except Exception:
                active_treaties = {}
                active_length = 0
        else:
            ingoing_treaties = {}
            active_treaties = {}
            ingoing_length = 0
            active_length = 0

        if userInCurCol and role_can_see(col_settings, "bank_balances", user_role):
            bankRaw = {
                "money": None,
                "rations": None,
                "oil": None,
                "coal": None,
                "uranium": None,
                "bauxite": None,
                "iron": None,
                "copper": None,
                "lead": None,
                "lumber": None,
                "components": None,
                "steel": None,
                "consumer_goods": None,
                "aluminium": None,
                "gasoline": None,
                "ammunition": None,
            }

            # OPTIMIZATION: Fetch all bank resources in ONE query instead of 15 queries
            resource_cols = ", ".join(bankRaw.keys())
            db.execute(
                f"SELECT {resource_cols} FROM colBanks WHERE colId=(%s)",
                (coalition_id,),
            )
            row = db.fetchone()
            if row:
                for i, resource in enumerate(bankRaw.keys()):
                    bankRaw[resource] = row[i]
        else:
            bankRaw = {}

        # flag already fetched in initial query above

        # Leaders, deputy leaders and domestic ministers should be able to
        # view and act on incoming join requests for Invite-Only coalitions.
        if (
            user_role in ["leader", "deputy_leader", "domestic_minister"]
            and colType != "Open"
            and userInCurCol
        ):
            # Use a single JOIN query to fetch request IDs, names, and messages
            db.execute(
                """SELECT r.reqId, u.username, r.message
                   FROM requests r
                   INNER JOIN users u ON r.reqId = u.id
                   WHERE r.colId=%s
                   ORDER BY r.reqId ASC""",
                (coalition_id,),
            )
            request_data = db.fetchall()

            # Debug: show request rows when rendering Applicants view
            try:
                print(
                    f"coalition.requests_on_page: coalition_id={coalition_id} user={cId} "
                    f"user_role={user_role} userInCurCol={userInCurCol} requests={request_data}",
                    flush=True,
                )
            except Exception:
                pass

            requestIds = [(r[0],) for r in request_data]
            requestNames = [r[1] for r in request_data]
            requestMessages = [r[2] for r in request_data]

            # Use an explicit name to avoid colliding with external modules or globals
            join_requests = zip(requestIds, requestNames, requestMessages)
        else:
            join_requests = []
            requestIds = []

        # COALITION BANK STUFF
        # Bank requests may be actioned by leader, deputy leaders and bankers
        if user_role in ["leader", "deputy_leader", "banker"] and userInCurCol:
            db.execute(
                """SELECT br.reqId, br.amount, br.resource, br.id, u.username
                   FROM colBanksRequests br
                   INNER JOIN users u ON br.reqId = u.id
                   WHERE br.colId=(%s)
                   ORDER BY br.id ASC""",
                (coalition_id,),
            )
            bankRequests = db.fetchall()
        else:
            bankRequests = []

        # Every member sees (and can cancel) their own pending requests.
        my_bank_requests = []
        if userInCurCol:
            try:
                db.execute(
                    "SELECT id, amount, resource FROM colBanksRequests "
                    "WHERE colId=%s AND reqId=%s ORDER BY id ASC",
                    (coalition_id, cId),
                )
                my_bank_requests = db.fetchall()
            except Exception:
                rollback_db_cursor(db)

        # Members list is now logged elsewhere for debugging if needed

        # Debugging info for failing deputy-applicant integration test
        try:
            app_pending_ids = [p[1] for p in pending_applications]
        except Exception:
            app_pending_ids = []
        try:
            req_ids = [r[0] for r in requestIds] if requestIds else []
        except Exception:
            req_ids = []
        # Print diagnostic info so it appears in CI logs regardless of logger level
        try:
            db.execute("SELECT username FROM users WHERE id=%s", (cId,))
            _urow = db.fetchone()
            cur_username = _urow[0] if _urow else None
        except Exception:
            cur_username = None

        print(
            f"coalition debug: coalition_id={coalition_id} colType={colType} user={cId}:{cur_username} "
            f"userInCurCol={userInCurCol} user_role={user_role} "
            f"pending_count={len(pending_applications) if isinstance(pending_applications, (list, tuple)) else 'unknown'} "
            f"request_count={len(requestIds) if isinstance(requestIds, (list, tuple)) else 'unknown'} "
            f"pending_ids={app_pending_ids} requestIds={req_ids}",
            flush=True,
        )

        # Fetch bank contribution history (visible to leaders and each member for their own row)
        bank_contributions = []
        my_personal_bank_balances = {}
        if userInCurCol:
            try:
                db.execute(
                    """
                    SELECT cbc.user_id, u.username, u.flag_data, cbc.resource, cbc.total_deposited, COALESCE(cbc.total_withdrawn, 0)
                    FROM col_bank_contributions cbc
                    JOIN users u ON u.id = cbc.user_id
                    WHERE cbc.coalition_id = %s
                    ORDER BY u.username, cbc.resource
                    """,
                    (coalition_id,),
                )
                bank_contributions = db.fetchall()
            except Exception:
                rollback_db_cursor(db)
                try:
                    db.execute(
                        """
                        SELECT cbc.user_id, u.username, NULL::text, cbc.resource, cbc.total_deposited, 0
                        FROM col_bank_contributions cbc
                        JOIN users u ON u.id = cbc.user_id
                        WHERE cbc.coalition_id = %s
                        ORDER BY u.username, cbc.resource
                        """,
                        (coalition_id,),
                    )
                    bank_contributions = db.fetchall()
                except Exception:
                    rollback_db_cursor(db)

        # Group contributions by user: {user_id: {username, flag_data, resources: {res: amount}, balances: {res: balance}}}
        contributions_by_user = {}
        for row in bank_contributions:
            uid, uname, flag_data, res, amt, withdrawn = row
            if uid not in contributions_by_user:
                contributions_by_user[uid] = {
                    "username": uname,
                    "flag_data": flag_data,
                    "resources": {},
                    "balances": {},
                }
            contributions_by_user[uid]["resources"][res] = amt
            contributions_by_user[uid]["balances"][res] = max(0, amt - withdrawn)
            if uid == cId:
                my_personal_bank_balances[res] = max(0, amt - withdrawn)

        my_deposit_protected = False
        protected_reserve_totals = {}
        if userInCurCol:
            my_deposit_protected = is_deposit_protected(db, coalition_id, cId)
            if user_role in ("leader", "deputy_leader", "banker"):
                protected_reserve_totals = protected_reserves(db, coalition_id)

        # Recent bank transaction log. Tax income is its own log so daily tax
        # rows don't push real deposits/withdrawals out of view (luciuskonst's
        # Coalition QOL wishlist). Who sees the whole coalition's log is a
        # coalition setting; everyone always sees their own transactions.
        can_see_all_bank_logs = userInCurCol and role_can_see(
            col_settings, "bank_logs", user_role
        )
        can_see_tax_logs = userInCurCol and role_can_see(
            col_settings, "tax_logs", user_role
        )
        bank_transactions = []
        tax_transactions = []
        if userInCurCol:
            try:
                bank_transactions = _fetch_bank_log(
                    db,
                    coalition_id,
                    "bank",
                    None if can_see_all_bank_logs else cId,
                    limit=RECENT_LOG_LIMIT,
                )
                if can_see_tax_logs:
                    tax_transactions = _fetch_bank_log(
                        db, coalition_id, "tax", None, limit=RECENT_LOG_LIMIT
                    )
            except Exception:
                rollback_db_cursor(db)

        # Members sharing with the coalition whose Revenue this viewer may open.
        revenue_viewable_ids = set()
        if userInCurCol and role_can_see(col_settings, "member_revenue", user_role):
            try:
                db.execute(
                    f"""
                    SELECT m.userid
                    FROM {_members_tbl()} m
                    JOIN users u ON u.id = m.userid
                    WHERE m.colid = %s AND m.userid <> %s
                      AND (
                        (u.coalition_builds_choice_set AND u.allow_coalition_builds)
                        OR (NOT u.coalition_builds_choice_set
                            AND (u.allow_coalition_builds OR %s))
                      )
                    """,
                    (coalition_id, cId, col_settings["share_builds_default"]),
                )
                revenue_viewable_ids = {r[0] for r in db.fetchall()}
            except Exception:
                rollback_db_cursor(db)

        # Coalition embargoes data
        embargoed_coalitions = list_coalition_embargoes(db, coalition_id)
        embargoing_coalitions = list_coalitions_embargoing(db, coalition_id)
        viewer_coalition_id = None
        viewer_coalition_name = None
        viewer_role = None
        viewer_is_leader = False
        is_embargoed_by_viewer_coalition = False
        target_is_embargoing_viewer = False

        if cId:
            viewer_coalition_id = _coalition_id_for_user(db, cId)
            if viewer_coalition_id:
                viewer_role = get_user_role(cId)
                viewer_is_leader = viewer_role in ["leader", "deputy_leader", "foreign_ambassador"]
                db.execute("SELECT name FROM colNames WHERE id=%s", (viewer_coalition_id,))
                col_row = db.fetchone()
                viewer_coalition_name = col_row[0] if col_row else None
                if int(viewer_coalition_id) != int(coalition_id):
                    is_embargoed_by_viewer_coalition = is_coalition_embargoed(
                        db, viewer_coalition_id, coalition_id
                    )
                    target_is_embargoing_viewer = is_coalition_embargoed(
                        db, coalition_id, viewer_coalition_id
                    )

        template = "coalition_v2.html" if is_theme_v2_enabled("coalition") else "coalition.html"
        return render_template(
            template,
            name=name,
            colId=coalition_id,
            coalition_id=coalition_id,
            user_role=user_role,
            embargoed_coalitions=embargoed_coalitions,
            embargoing_coalitions=embargoing_coalitions,
            viewer_coalition_id=viewer_coalition_id,
            viewer_coalition_name=viewer_coalition_name,
            viewer_role=viewer_role,
            viewer_is_leader=viewer_is_leader,
            is_embargoed_by_viewer_coalition=is_embargoed_by_viewer_coalition,
            target_is_embargoing_viewer=target_is_embargoing_viewer,
            description=description,
            colType=colType,
            userInCol=userInCol,
            join_requests=join_requests,
            userInCurCol=userInCurCol,
            total_influence=total_influence,
            average_influence=average_influence,
            total_population=total_population,
            average_population=average_population,
            leaders=leaders,
            flag=flag,
            bankRequests=bankRequests,
            active_treaties=active_treaties,
            bankRaw=bankRaw,
            ingoing_length=ingoing_length,
            active_length=active_length,
            member_roles=member_roles,
            ingoing_treaties=ingoing_treaties,
            zip=zip,
            requestIds=requestIds,
            members=members,
            pending_applications=pending_applications,
            name_changes_used=name_changes_used,
            contributions_by_user=contributions_by_user,
            my_personal_bank_balances=my_personal_bank_balances,
            my_deposit_protected=my_deposit_protected,
            protected_reserve_totals=protected_reserve_totals,
            bank_transactions=bank_transactions,
            tax_transactions=tax_transactions,
            can_see_all_bank_logs=can_see_all_bank_logs,
            can_see_tax_logs=can_see_tax_logs,
            recent_log_limit=RECENT_LOG_LIMIT,
            my_bank_requests=my_bank_requests,
            revenue_viewable_ids=revenue_viewable_ids,
            col_settings=col_settings,
            role_labels=role_labels,
            coalition_roles=COALITION_ROLES,
            default_role_labels=DEFAULT_ROLE_LABELS,
            info_access_labels=INFO_ACCESS_LABELS,
            role_label_max_len=ROLE_LABEL_MAX_LEN,
            builds_choice_set=builds_choice_set,
            current_user_id=cId,
            # Coalition statistics
            coalitionProvinces=coalition_provinces,
            coalitionAverageProvinces=coalition_avg_provinces,
            coalitionCities=coalition_cities,
            coalitionAverageCities=coalition_avg_cities,
            coalitionLand=coalition_land,
            coalitionAverageLand=coalition_avg_land,
            tax_rate=tax_rate,
            allow_coalition_builds=allow_coalition_builds,
            build_share_qualifying_roles=BUILD_SHARE_QUALIFYING_ROLES,
            all_resources=["money"]
            + __import__("app_core.economy.ledger_goods", fromlist=["x"]).visible(variables.RESOURCES),
        )


# Route for establishing a coalition
def establish_coalition():
    with get_request_cursor() as db:
        # Check if user is already in a coalition (for both GET and POST)
        db.execute(
            f"SELECT colid FROM {_members_tbl()} WHERE userid=%s",
            (session["user_id"],),
        )
        existing = db.fetchone()
        if existing:
            coalition_id = _coalition_id_for_user(db, session["user_id"])
            if coalition_id:
                flash("You are already in a coalition.")
                return redirect(f"/coalition/{coalition_id}")
            return _no_coalition_response()

    if request.method == "POST":
        with get_request_cursor() as db:
            cType = request.form.get("type")
            name = request.form.get("name")
            desc = request.form.get("description")

            if not name or not cType:
                return error(400, "Name and type are required")

            if cType not in ["Open", "Invite Only"]:
                return error(400, "Invalid coalition type")

            # Check if coalition name already exists
            db.execute("SELECT id FROM colNames WHERE name = %s", (name,))
            if db.fetchone():
                return error(
                    400,
                    "The coalition name is already taken. Please choose a different name.",
                )

            if len(str(name)) > 40:
                return error(
                    400,
                    "Name too long! the coalition name needs to be under 40 characters",
                )
            else:
                date = str(datetime.date.today())
                recruiting = True if request.form.get("recruiting") == "on" else False
                insert_query = (
                    "INSERT INTO colNames (name, type, description, date, recruiting) "
                    "VALUES (%s, %s, %s, %s, %s)"
                )
                db.execute(insert_query, (name, cType, desc, date, recruiting))

                db.execute("SELECT id FROM colNames WHERE name = (%s)", (name,))
                coalition_row = db.fetchone()
                if not coalition_row:
                    return error(500, "Failed to create coalition")
                coalition_id = coalition_row[0]

                # Inserts the user as the leader of the coalition
                db.execute(
                    f"INSERT INTO {_members_tbl()} (colid, userid, role) VALUES (%s, %s, %s)",
                    (coalition_id, session["user_id"], "leader"),
                )

                # Coalition metadata already stored in colNames above

                # Inserts the coalition into the table for coalition banks
                db.execute("INSERT INTO colBanks (colId) VALUES (%s)", (coalition_id,))

                return redirect(
                    f"/coalition/{coalition_id}"
                )  # Redirects to the new coalition's page
    else:
        template = "establish_coalition_v2.html" if is_theme_v2_enabled("establish_coalition") else "establish_coalition.html"
        return render_template(template)


# Route for viewing all existing coalitions
def coalitions():
    """Coalition rankings page - optimized with SQL search/filter and pagination"""
    with get_request_cursor() as db:
        search = request.values.get("search", "").strip()
        raw_sort = request.values.get("sort")
        sort = raw_sort
        sortway = request.values.get("sortway")
        page = request.values.get("page", default=1, type=int)
        per_page = request.values.get("per_page", default=50, type=int)
        if per_page not in [50, 100, 150]:
            per_page = 50

        # Build WHERE clause for search and type filter
        where_conditions = []
        params = []

        if search:
            # Search by coalition name or ID
            if search.isdigit():
                where_conditions.append("cn.id = %s")
                params.append(int(search))
            else:
                where_conditions.append("cn.name ILIKE %s")
                params.append(f"%{search}%")

        # Type filter
        if sort == "invite_only":
            where_conditions.append("cn.type = 'Invite Only'")
        elif sort == "open":
            where_conditions.append("cn.type = 'Open'")

        where_clause = ""
        if where_conditions:
            where_clause = "WHERE " + " AND ".join(where_conditions)

        # Determine ORDER BY clause
        actual_sort = (
            sort if sort and sort not in ["open", "invite_only"] else "influence"
        )
        if not sortway:
            sortway = "desc"

        order_dir = "DESC" if sortway == "desc" else "ASC"
        if actual_sort == "influence":
            order_by = f"total_influence {order_dir}"
        elif actual_sort == "members":
            order_by = f"members {order_dir}"
        elif actual_sort == "age":
            # Age: older = smaller date, so reverse the direction
            order_by = f"cn.date {'ASC' if sortway == 'desc' else 'DESC'}"
        else:
            order_by = f"total_influence {order_dir}"

        # Count total matching coalitions
        count_query = f"""
            SELECT COUNT(DISTINCT cn.id)
            FROM colNames cn
            INNER JOIN {_members_tbl()} coal ON cn.id = coal.colid
            {where_clause}
        """
        db.execute(count_query, tuple(params))
        count_row = db.fetchone()
        total_count = (count_row[0] or 0) if count_row else 0

        # Calculate pagination
        total_pages = max(1, (total_count + per_page - 1) // per_page)
        if page < 1:
            page = 1
        if page > total_pages:
            page = total_pages
        offset = (page - 1) * per_page

        # Main query with pagination - all filtering/sorting in SQL
        # flag_data is fetched here so templates can inline it as a data URI
        # and avoid 22 separate /flag/coalition/X sub-requests per page.
        member_influence_sql = influence_subquery_sql(f"SELECT userid FROM {_members_tbl()}")
        main_query_flag = f"""
            SELECT
                cn.id AS coalition_id,
                cn.type,
                cn.name,
                cn.flag,
                COUNT(DISTINCT cm.userid) AS members,
                cn.date AS date,
                COALESCE(SUM(prov.influence), 0) AS total_influence,
                cn.flag_data
            FROM colNames cn
            LEFT JOIN {_members_tbl()} cm ON cn.id = cm.colid
            LEFT JOIN (
                SELECT inf.user_id AS userid, inf.influence
                FROM {member_influence_sql} inf
                JOIN users u ON u.id = inf.user_id
                WHERE u.auth_type IS DISTINCT FROM 'bot' AND NOT COALESCE(u.hidden_from_rankings, FALSE)
            ) prov ON cm.userid = prov.userid
            {where_clause}
            GROUP BY cn.id, cn.name, cn.type, cn.flag, cn.date, cn.flag_data
            ORDER BY {order_by}
            LIMIT %s OFFSET %s
        """
        main_query_no_flag = f"""
            SELECT
                cn.id AS coalition_id,
                cn.type,
                cn.name,
                cn.flag,
                COUNT(DISTINCT cm.userid) AS members,
                cn.date AS date,
                COALESCE(SUM(prov.influence), 0) AS total_influence,
                NULL::text AS flag_data
            FROM colNames cn
            LEFT JOIN {_members_tbl()} cm ON cn.id = cm.colid
            LEFT JOIN (
                SELECT inf.user_id AS userid, inf.influence
                FROM {member_influence_sql} inf
                JOIN users u ON u.id = inf.user_id
                WHERE u.auth_type IS DISTINCT FROM 'bot' AND NOT COALESCE(u.hidden_from_rankings, FALSE)
            ) prov ON cm.userid = prov.userid
            {where_clause}
            GROUP BY cn.id, cn.name, cn.type, cn.flag, cn.date
            ORDER BY {order_by}
            LIMIT %s OFFSET %s
        """
        page_args = tuple(params) + (per_page, offset)
        try:
            db.execute(main_query_flag, page_args)
            coalitionsDb = db.fetchall()
        except Exception:
            rollback_db_cursor(db)
            db.execute(main_query_no_flag, page_args)
            coalitionsDb = db.fetchall()

        default_flag_src = "/static/flags/default_flag.jpg"

        coalitions_list = []
        for row in coalitionsDb:
            (
                col_id,
                col_type,
                name,
                flag,
                members,
                col_date,
                influence,
                flag_data,
            ) = row

            # Build inline flag src to avoid per-row /flag/ sub-requests.
            # If the coalition has a base64 blob, inline it as a data URI;
            # otherwise fall back to the default static flag image.
            if flag_data:
                import base64 as _b64

                try:
                    raw = _b64.b64decode(flag_data)
                    if raw[:8] == b"\x89PNG\r\n\x1a\n":
                        mime = "image/png"
                    elif raw[:2] == b"\xff\xd8":
                        mime = "image/jpeg"
                    else:
                        mime = "image/png"
                    flag_src = f"data:{mime};base64,{flag_data}"
                except Exception:
                    flag_src = default_flag_src
            else:
                flag_src = default_flag_src

            # Calculate unix timestamp for display
            try:
                date_obj = datetime.datetime.fromisoformat(str(col_date))
                unix = int((date_obj - datetime.datetime(1970, 1, 1)).total_seconds())
            except (ValueError, TypeError):
                unix = 0

            coalitions_list.append(
                {
                    "id": col_id,
                    "type": col_type,
                    "name": name,
                    "flag": flag,
                    "flag_src": flag_src,
                    "members": members,
                    "date": col_date,
                    "influence": influence,
                    "unix": unix,
                }
            )

        template = "coalitions_v2.html" if is_theme_v2_enabled("coalitions") else "coalitions.html"
        return render_template(
            template,
            coalitions=coalitions_list,
            sort=actual_sort,
            sortway=sortway,
            search=search,
            selected_sort=raw_sort,
            current_page=page,
            total_pages=total_pages,
            total_count=total_count,
            per_page=per_page,
        )


# Route for joining a coalition
def join_col(coalition_id):
    with get_request_cursor() as db:
        cId = session["user_id"]

        existing_id = _coalition_id_for_user(db, cId)
        if existing_id:
            flash("You're already in a coalition.")
            return redirect(f"/coalition/{existing_id}")

        db.execute("SELECT type FROM colNames WHERE id=%s", (coalition_id,))
        row = db.fetchone()
        if not row:
            return error(404, "Coalition not found")
        colType = row[0]

        if colType == "Open":
            db.execute(f"SELECT COUNT(*) FROM {_members_tbl()} WHERE colid=%s", (coalition_id,))
            if db.fetchone()[0] >= 15:
                return error(400, "This coalition has reached the maximum limit of 15 members")

            db.execute(
                f"INSERT INTO {_members_tbl()} (colid, userid, role) VALUES (%s, %s, %s)",
                (coalition_id, cId, "member"),
            )
        else:
            # Check for existing join request (SELECT 1 is explicit and avoids SQL syntax errors)
            db.execute(
                "SELECT 1 FROM requests WHERE colId=%s AND reqId=%s",
                (coalition_id, cId),
            )
            duplicate = db.fetchone()
            if duplicate is not None:
                return error(
                    400, "You've already submitted a request to join this coalition"
                )

            message = request.form.get("message", "")
            db.execute(
                "INSERT INTO requests (colId, reqId, message) VALUES (%s, %s, %s)",
                (coalition_id, cId, message),
            )
            # Invalidate cached coalition page so leaders/deputies see the new
            # join request immediately (avoid serving a stale cached page).
            try:
                from database import invalidate_view_cache

                invalidate_view_cache("coalition", page=f"/coalition/{coalition_id}")
                print(
                    f"join_col: invalidated coalition cache for coalition_id={coalition_id}",
                    flush=True,
                )
            except Exception as e:
                print(f"join_col: cache invalidation failed: {e}", flush=True)

        return redirect(
            f"/coalition/{coalition_id}"
        )  # Redirects to the joined coalitions page


# Route for leaving a coalition
def leave_col(coalition_id):
    with get_request_cursor() as db:
        cId = session["user_id"]
        role = get_user_role(cId)

        if role == "leader":
            return error(400, "Can't leave coalition, you're the leader")

        db.execute(
            f"DELETE FROM {_members_tbl()} WHERE userid=%s AND colid=%s",
            (cId, coalition_id),
        )

    return redirect("/coalitions")


# Route for redirecting to the user's coalition
def my_coalition():
    members_tbl = _coalition_members_sql()
    if not members_tbl:
        return redirect("/")
    with get_request_cursor() as db:
        cId = session["user_id"]
        coalition_id = _coalition_id_for_user(db, cId)
        if not coalition_id:
            return _no_coalition_response()

    return redirect(f"/coalition/{coalition_id}")


# Self-service opt-in toggle for "share my province-planning access with
# coalition leadership" (Kurai's suggestion, seconded by germanicusjuliuscaesar
# for the domestic minister role -- suggestions channel, 2026-09-17). Always
# acts on the LOGGED-IN user's own row -- there is no target-user parameter,
# so this route can never be used to flip someone else's setting.
def toggle_build_sharing():
    cId = session["user_id"]
    enabled = request.form.get("enabled") in ("on", "true", "1")

    with get_request_cursor() as db:
        db.execute(
            "UPDATE users SET allow_coalition_builds=%s, "
            "coalition_builds_choice_set=TRUE WHERE id=%s",
            (enabled, cId),
        )
        coalition_id = _coalition_id_for_user(db, cId)

    if coalition_id:
        try:
            invalidate_view_cache("coalition", page=f"/coalition/{coalition_id}")
        except Exception as e:
            print(f"toggle_build_sharing: cache invalidation failed: {e}", flush=True)

    flash(
        "Coalition build-sharing enabled."
        if enabled
        else "Coalition build-sharing disabled."
    )

    if coalition_id:
        return redirect(f"/coalition/{coalition_id}#general")
    return redirect("/")


# Route for giving someone a role in your coalition
def give_position():
    with get_request_cursor() as db:
        cId = session["user_id"]

        coalition_id = _coalition_id_for_user(db, cId)
        if not coalition_id:
            return _no_coalition_response()

        user_role = get_user_role(cId)

        if user_role not in ["leader", "deputy_leader", "domestic_minister"]:
            return error(400, "You're not a leader")

        # DO NOT EDIT LIST. USED FOR RANKS
        roles = [
            "leader",
            "deputy_leader",
            "domestic_minister",
            "banker",
            "tax_collector",
            "foreign_ambassador",
            "general",
            "member",
            "kick",
        ]

        role = request.form.get("role")

        if role not in roles:
            return error(400, "No such role exists")

        username = request.form.get("username")

        # The user id for the person being given the role
        try:
            db.execute(
                f"SELECT users.id, {_members_tbl()}.colid, {_members_tbl()}.role "
                f"FROM users INNER JOIN {_members_tbl()} ON users.id={_members_tbl()}.userid "
                "WHERE users.username=%s",
                (username,),
            )
            roleer, roleer_col, current_roleer_role = db.fetchone()

            if roleer_col != coalition_id:
                return error(400, "User isn't in your coalition.")

            if roleer == cId:
                return error(400, "You can't change your own position.")

        except TypeError:
            return error(400, "No such user found")

        # Ensure users cannot grant roles higher than or equal to their own, and cannot edit users higher than or equal to them.
        # Smaller index in the roles list means a HIGHER rank.
        if user_role != "leader":
            # If the role they want to give has a smaller index (higher rank) than their own role, reject it.
            if roles.index(role) <= roles.index(user_role):
                return error(400, "Can't grant or edit roles equal to or higher than your own.")
            
            # If the user they are trying to edit has a smaller index (higher rank) than their own role, reject it.
            if roles.index(current_roleer_role) <= roles.index(user_role):
                return error(400, "Can't edit role for a person higher or equal rank to you.")
        else:
            # Leaders can grant any role, but even they shouldn't be able to edit someone who is already a leader
            if roles.index(current_roleer_role) < roles.index(user_role):
                return error(400, "Can't edit role for a person higher rank than you.")

        if role == "kick":
            db.execute(
                f"DELETE FROM {_members_tbl()} WHERE userid=%s AND colid=%s",
                (roleer, coalition_id),
            )
            print(f"give_position: kicked user_id={roleer} from coalition_id={coalition_id}", flush=True)
        else:
            db.execute(
                f"UPDATE {_members_tbl()} SET role=%s WHERE userid=%s AND colid=%s",
                (role, roleer, coalition_id),
            )
            print(f"give_position: set role={role} for user_id={roleer}", flush=True)

        # Invalidate cached coalition page(s) so the promoted user (and
        # other viewers) see the updated role / applicants immediately.
        try:
            from database import invalidate_view_cache

            invalidate_view_cache(
                "coalition", user_id=roleer, page=f"/coalition/{coalition_id}"
            )
            print(
                f"give_position: invalidated coalition cache for user_id={roleer} coalition_id={coalition_id}",
                flush=True,
            )
        except Exception as e:
            print(f"give_position: cache invalidation failed: {e}", flush=True)

        return redirect(f"/coalition/{coalition_id}#government")


def build_ingoing_treaties(rows):
    """Template view of pending treaty offers.

    ``rows`` are ``(treaty_id, offering_coalition_id, treaty_name, description,
    offering_coalition_name)`` tuples. Every value is a plain list in the same order,
    so the template can ``zip`` them into one row per offer.
    """
    return {
        "ids": [r[0] for r in rows],
        "col_ids": [r[1] for r in rows],
        "treaty_names": [r[2] for r in rows],
        "treaty_descriptions": [r[3] for r in rows],
        "col_names": [r[4] for r in rows],
    }


def _request_coalition_id(db, applicant_id, actor_id):
    """Coalition holding ``applicant_id``'s join request that ``actor_id`` belongs to.

    ``requests`` is not unique on the applicant: a user can apply to several
    invite-only coalitions. Taking whichever row Postgres returns first sent the
    leader of the *other* coalition to "Insufficient permissions". Falls back to the
    unscoped lookup so callers outside any such coalition still get the permission
    error rather than "no request".
    """
    db.execute(
        f"SELECT r.colId FROM requests r JOIN {_members_tbl()} m "
        "ON m.colid = r.colId AND m.userid = %s WHERE r.reqId = %s ORDER BY r.colId",
        (actor_id, applicant_id),
    )
    row = db.fetchone()
    if row:
        return row[0]
    db.execute("SELECT colId FROM requests WHERE reqId=%s ORDER BY colId", (applicant_id,))
    row = db.fetchone()
    return row[0] if row else None


# Route for accepting a coalition join request
def adding(uId):
    with get_request_cursor() as db:
        cId = session["user_id"]
        coalition_id = _request_coalition_id(db, uId, cId)
        if coalition_id is None:
            return error(400, "User hasn't posted a request to join")

        guard = _require_coalition_member(
            db,
            cId,
            coalition_id,
            roles=["leader", "deputy_leader", "domestic_minister"],
        )
        if guard:
            return guard

        members_tbl = _members_tbl()

        db.execute(f"SELECT COUNT(*) FROM {members_tbl} WHERE colid=%s", (coalition_id,))
        if db.fetchone()[0] >= 15:
            return error(400, "This coalition has reached the maximum limit of 15 members")

        db.execute(
            "DELETE FROM requests WHERE reqId=(%s) AND colId=(%s)",
            (uId, coalition_id),
        )
        db.execute(
            f"INSERT INTO {members_tbl} (colid, userid, role) VALUES (%s, %s, %s) "
            "ON CONFLICT (userid) DO NOTHING",
            (coalition_id, uId, "member"),
        )

        # Invalidate coalition page cache so leaders/deputies see the new member
        try:
            from database import invalidate_view_cache

            invalidate_view_cache("coalition", page=f"/coalition/{coalition_id}")
            print(
                f"adding: invalidated coalition cache for coalition_id={coalition_id}",
                flush=True,
            )
        except Exception as e:
            print(f"adding: cache invalidation failed: {e}", flush=True)

        return redirect(f"/coalition/{coalition_id}#government")


# Route for removing a join request
def removing_requests(uId):
    with get_request_cursor() as db:
        cId = session["user_id"]
        coalition_id = _request_coalition_id(db, uId, cId)
        if coalition_id is None:
            return error(400, "User hasn't posted a request to join this coalition.")

        guard = _require_coalition_member(
            db,
            cId,
            coalition_id,
            roles=["leader", "deputy_leader", "domestic_minister"],
        )
        if guard:
            return guard

        db.execute(
            "DELETE FROM requests WHERE reqId=(%s) AND colId=(%s)",
            (uId, coalition_id),
        )

        # Invalidate cached coalition page so applicants/leader panel updates
        try:
            from database import invalidate_view_cache

            invalidate_view_cache("coalition", page=f"/coalition/{coalition_id}")
            print(
                f"removing_requests: invalidated coalition cache for coalition_id={coalition_id}",
                flush=True,
            )
        except Exception as e:
            print(f"removing_requests: cache invalidation failed: {e}", flush=True)

        return redirect(f"/coalition/{coalition_id}#government")


# Route for deleting a coalition
def delete_coalition(coalition_id):
    cId = session["user_id"]

    with get_request_cursor() as db:
        guard = _require_coalition_member(db, cId, coalition_id, roles=["leader"])
        if guard:
            return guard

        db.execute("SELECT name FROM colNames WHERE id=(%s)", (coalition_id,))
        row = db.fetchone()
        if not row:
            return error(404, "Coalition not found")
        coalition_name = row[0]

        db.execute("DELETE FROM colNames WHERE id=(%s)", (coalition_id,))
        members_tbl = _members_tbl()
        db.execute(f"DELETE FROM {members_tbl} WHERE colid=%s", (coalition_id,))
        db.execute("DELETE FROM col_role_names WHERE coalition_id=%s", (coalition_id,))

    flash(f"{coalition_name} coalition was deleted.")

    return redirect("/")


# Route for updating name, description, flag of coalition
def update_col_info(coalition_id):
    cId = session["user_id"]

    with get_request_cursor() as db:
        guard = _require_coalition_member(db, cId, coalition_id, roles=["leader"])
        if guard:
            return guard

    ALLOWED_EXTENSIONS = ["png", "jpg", "jpeg"]

    def allowed_file(filename):
        return (
            "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
        )

    flag = request.files.get("flag_input")
    if flag and flag.filename:  # Check both file exists AND has a filename
        if allowed_file(flag.filename):
            # Check if the user already has a flag
            with get_request_cursor() as db:
                db.execute("SELECT flag FROM colNames WHERE id=(%s)", (coalition_id,))
                row = db.fetchone()
                if row and row[0]:
                    current_flag = row[0]
                    try:
                        os.remove(
                            os.path.join(
                                current_app.config["UPLOAD_FOLDER"], current_flag
                            )
                        )
                    except OSError:
                        pass

            # Save the file to database for persistent storage
            from helpers import compress_flag_image

            # Compress and resize flag for fast storage/retrieval
            flag_data, extension = compress_flag_image(flag, max_size=300, quality=85)
            filename = f"col_flag_{coalition_id}.{extension}"

            with get_request_cursor() as db:
                db.execute(
                    "UPDATE colNames SET flag=(%s), flag_data=(%s) WHERE id=(%s)",
                    (filename, flag_data, coalition_id),
                )

            # Also save to filesystem for backward compatibility
            flag.seek(0)  # Reset file pointer after read
            flag.save(os.path.join(current_app.config["UPLOAD_FOLDER"], filename))

            # Invalidate coalition influence cache so flag changes show
            from database import query_cache

            query_cache.invalidate(f"coalition_influence_{coalition_id}")

            # Also invalidate the /flag/coalition/<id> image route's own
            # in-process cache -- separate from query_cache, was only
            # expiring on its 5-minute TTL otherwise.
            from app_core.main.routes import serve_flag

            getattr(serve_flag, "_cache", {}).pop(f"coalition_{coalition_id}", None)
        else:
            return error(400, "File format not supported")

    with get_request_cursor() as db:
        # Application type
        application_type = request.form.get("application_type")
        if application_type not in ["", "Open", "Invite Only"]:
            return error(400, "No such type")

        if application_type != "":
            db.execute(
                "UPDATE colNames SET type=%s WHERE id=%s",
                (application_type, coalition_id),
            )
            # Invalidate cached coalition page so viewers see the new application
            # type immediately instead of a cached version.
            try:
                from database import invalidate_view_cache

                invalidate_view_cache("coalition", page=f"/coalition/{coalition_id}")
                print(
                    f"update_col_info: invalidated coalition cache for coalition_id={coalition_id}",
                    flush=True,
                )
            except Exception as e:
                print(f"update_col_info: cache invalidation failed: {e}", flush=True)

        # Description
        description = request.form.get("description")
        if description not in [None, "None", ""]:
            db.execute(
                "UPDATE colNames SET description=%s WHERE id=%s",
                (description, coalition_id),
            )

        # Coalition Name Change
        new_name = request.form.get("name")
        if new_name and new_name.strip():
            new_name = new_name.strip()

            # Get current name and rename count
            db.execute(
                "SELECT name, name_changes_used FROM colNames WHERE id=%s",
                (coalition_id,),
            )
            col_row = db.fetchone()
            if col_row:
                current_name = col_row[0]
                renames_used = col_row[1] if col_row[1] else 0

                # Only allow rename if the name is different
                if new_name != current_name:
                    # Check if name is already taken
                    db.execute(
                        "SELECT id FROM colNames WHERE name=%s AND id != %s",
                        (new_name, coalition_id),
                    )
                    if db.fetchone():
                        return error(
                            400, f"Coalition name '{new_name}' is already taken"
                        )

                    # Check if this is beyond the free rename (first rename is free, subsequent ones cost gold)
                    if renames_used > 0:
                        # Charge gold for rename (500,000 gold)
                        RENAME_COST = 500000
                        db.execute(
                            "SELECT gold FROM stats WHERE id = %s",
                            (cId,),
                        )
                        money_row = db.fetchone()
                        user_gold = money_row[0] if money_row else 0

                        if user_gold < RENAME_COST:
                            return error(
                                400,
                                f"Renaming a coalition (after the first free rename) costs {RENAME_COST:,} gold. You have {user_gold:,} gold available.",
                            )

                        # Atomic: the read above isn't locked.
                        try:
                            ledger.spend_gold(db, cId, RENAME_COST)
                        except ledger.InsufficientFunds:
                            return error(400, f"Renaming a coalition costs {RENAME_COST:,} gold.")

                    # Update the name and increment change counter
                    db.execute(
                        "UPDATE colNames SET name=%s, name_changes_used=%s WHERE id=%s",
                        (new_name, renames_used + 1, coalition_id),
                    )

    return redirect(f"/coalition/{coalition_id}#settings")


# Coalition bank stuff


def _invalidate_bank_caches(coalition_id):
    """Clear cached /coalition and /my_coalition responses after a bank
    mutation. Both views are cached for 30s (cache_response); without this,
    deposits/withdrawals/requests and their accept/deny can appear to "hang
    around" or not show up for up to 30s after the action completes. Cleared
    broadly (not just for the acting user) since other officers viewing the
    same coalition's bank need the update too.
    """
    invalidate_view_cache("coalition", page=f"/coalition/{coalition_id}")
    invalidate_view_cache("my_coalition")


# Route for depositing resources into the bank
def deposit_into_bank(coalition_id):
    cId = session["user_id"]

    with get_request_cursor() as db:
        guard = _require_coalition_member(db, cId, coalition_id)
        if guard:
            return guard
        frozen = _ledger_bank_frozen(db, cId)
        if frozen:
            flash("Bank access is frozen while you are blockaded: " + str(frozen), "warning")
            return redirect(f"/coalition/{coalition_id}#bank")

    # Determine deposit destination:
    # "alliance": Deposited directly into coalition bank reserves as donation / payment.
    #             Does NOT credit member's personal withdrawable balance.
    # "personal": Deposited into member's personal balance (withdrawable without banker approval).
    # Fail closed: a donation cannot be undone by the player, so it is never
    # the default. A request without an explicit destination is rejected
    # (e.g. a stale page or a script) instead of silently donating.
    dest = (
        request.form.get("deposit_destination")
        or request.form.get("deposit_type")
        or ""
    ).lower().strip()
    if dest not in ("alliance", "personal"):
        flash("Choose Personal Deposit or Donate to Alliance, then try again.", "warning")
        return redirect(f"/coalition/{coalition_id}#bank")
    is_personal = (dest == "personal")

    resources = ["money"] + variables.RESOURCES

    deposited_resources = []

    for res in resources:
        try:
            resource = request.form.get(res)
        except (KeyError, AttributeError):
            resource = ""

        if resource is not None and resource != "":
            resource = resource.replace(",", "").strip()
            if not resource:
                continue
            try:
                resource_amount = int(resource)
            except (ValueError, TypeError):
                return error(400, f"Invalid amount for {res}")
            if resource_amount > 0:
                res_tuple = (res, resource_amount)
                deposited_resources.append(res_tuple)

    # Whitelist of valid colBanks column names
    _VALID_BANK_COLUMNS = frozenset(["money"] + variables.RESOURCES)

    def deposit(resource, amount, db):
        # Validate resource name against whitelist before using in SQL
        if resource not in _VALID_BANK_COLUMNS:
            return error(400, f"Invalid resource: {resource}")

        # Removes the resource from the giver

        # If the resource is money, removes the money from the seller
        if resource == "money":
            try:
                ledger.spend_gold(db, cId, amount)
            except ledger.InsufficientFunds:
                return error(400, "You don't have enough money")

        # If it isn't, removes the resource from the giver
        else:
            # Get resource_id from resource_dictionary
            db.execute(
                "SELECT resource_id FROM resource_dictionary WHERE name = %s",
                (resource,),
            )
            resource_row = db.fetchone()
            if not resource_row:
                return error(400, f"Invalid resource: {resource}")

            if amount < 1:
                return error(400, "Amount cannot be less than 1")

            try:
                ledger.spend_resources(db, cId, {resource: amount})
            except ledger.InsufficientFunds:
                return error(400, f"You don't have enough {resource}")

        # Gives the coalition the resource
        update_statement = f"UPDATE colBanks SET {resource}={resource}+%s WHERE colId=%s"
        db.execute(update_statement, (amount, coalition_id))

        if is_personal:
            # Credit the member's personal balance. This is NOT best-effort:
            # if it fails the whole request errors and rolls back (money,
            # resource and vault update included) so a personal deposit can
            # never silently turn into an irreversible donation.
            # total_withdrawn is clamped to the old total_deposited so a
            # legacy "payout larger than deposits" hole (see withdraw())
            # cannot swallow this deposit.
            db.execute(
                """
                INSERT INTO col_bank_contributions (coalition_id, user_id, resource, total_deposited)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (coalition_id, user_id, resource)
                DO UPDATE SET
                    total_withdrawn = LEAST(
                        COALESCE(col_bank_contributions.total_withdrawn, 0),
                        col_bank_contributions.total_deposited
                    ),
                    total_deposited = col_bank_contributions.total_deposited + EXCLUDED.total_deposited
                """,
                (coalition_id, cId, resource, amount),
            )

        log_kind = "personal" if is_personal else "donation"
        db.execute(
            """
            INSERT INTO col_bank_transactions
                (coalition_id, user_id, actor_id, resource, amount, direction, kind)
            VALUES (%s, %s, %s, %s, %s, 'deposit', %s)
            """,
            (coalition_id, cId, cId, resource, amount, log_kind),
        )

    with get_request_cursor() as db:
        for resource in deposited_resources:
            name = resource[0]
            amount = resource[1]
            res_err = deposit(name, amount, db)
            if res_err is not None:
                return res_err

    _invalidate_bank_caches(coalition_id)
    if is_personal:
        flash("Deposited into your personal bank account.", "success")
    else:
        flash("Donated to alliance bank reserves.", "success")
    return redirect(f"/coalition/{coalition_id}#bank")


# Function for withdrawing a resource from the bank
def withdraw(resource, amount, user_id, coalition_id, actor_id=None):
    # actor_id: who performed the withdrawal (a banker approving someone
    # else's request); defaults to user_id for a direct self-withdrawal.
    if actor_id is None:
        actor_id = user_id

    # Whitelist of valid colBanks column names
    _VALID_BANK_COLUMNS = frozenset(["money"] + variables.RESOURCES)
    if resource not in _VALID_BANK_COLUMNS:
        return error(400, f"Invalid resource: {resource}")

    with get_request_cursor() as db:
        if amount < 1:
            return error(400, "Amount cannot be less than 1")

        # Safe Personal Deposit: don't let a payout dip the vault below what
        # protected members have deposited. Lock the vault row so the check
        # and the debit below see the same balance.
        db.execute(f"SELECT {resource} FROM colBanks WHERE colId=%s FOR UPDATE", (coalition_id,))
        vault_row = db.fetchone()
        reserved = protected_reserve_after(db, coalition_id, resource, user_id, amount)
        if reserved and vault_row and vault_row[0] - amount < reserved:
            flash(
                f"{reserved:,} {resource} in the vault is reserved for members "
                "who protected their personal deposits.",
                "warning",
            )
            return redirect(f"/coalition/{coalition_id}#bank")

        # Removes the resource from the coalition bank atomically
        update_statement = f"UPDATE colBanks SET {resource}={resource}-%s WHERE colId=%s AND {resource}>=%s RETURNING {resource}"
        db.execute(update_statement, (amount, coalition_id, amount))
        row = db.fetchone()
        if not row:
            flash(f"Your coalition doesn't have enough {resource}.", "warning")
            return redirect(f"/coalition/{coalition_id}#bank")
        new_resource = row[0]

        current_app.logger.info(
            (
                f"withdraw: coalition_id={coalition_id} resource={resource} amount={amount} "
                f"bank_after={new_resource}"
            )
        )

        # Gives the leader his resource
        # If the resource is money, gives him money
        if resource == "money":
            ledger.credit_gold(db, user_id, amount)
            db.execute("SELECT gold FROM stats WHERE id = %s", (user_id,))
            row = db.fetchone()
            new_money = row[0] if row else 0
            current_app.logger.info(
                (
                    f"withdraw: user_id={user_id} "
                    f"gold_after={new_money}"
                )
            )

        # If the resource is not money, gives him that resource
        else:
            # Get resource_id from resource_dictionary
            db.execute(
                "SELECT resource_id FROM resource_dictionary WHERE name = %s",
                (resource,),
            )
            resource_row = db.fetchone()
            if not resource_row:
                current_app.logger.error(f"Invalid resource in withdraw: {resource}")
                return error(400, f"Invalid resource: {resource}")

            ledger.credit_resources(db, user_id, {resource: amount})
            current_app.logger.info(
                (
                    f"withdraw: user_id={user_id} "
                    f"{resource}_after=updated"
                )
            )

        try:
            db.execute("SAVEPOINT txn_log")
            db.execute(
                """
                INSERT INTO col_bank_transactions
                    (coalition_id, user_id, actor_id, resource, amount, direction)
                VALUES (%s, %s, %s, %s, %s, 'withdraw')
                """,
                (coalition_id, user_id, actor_id, resource, amount),
            )
        except Exception:
            db.execute("ROLLBACK TO SAVEPOINT txn_log")

        # Banker-approved payouts count against the recipient's personal
        # balance too; otherwise a member could be paid back by a banker and
        # then withdraw the same deposit again via withdraw_personal_from_bank.
        # Capped at total_deposited: a payout larger than the member's own
        # deposits must not leave a hidden negative balance that silently
        # absorbs their next personal deposits (the "Bank bug").
        try:
            db.execute("SAVEPOINT personal_bal")
            db.execute(
                """
                UPDATE col_bank_contributions
                SET total_withdrawn = LEAST(
                    total_deposited, COALESCE(total_withdrawn, 0) + %s
                )
                WHERE coalition_id = %s AND user_id = %s AND resource = %s
                """,
                (amount, coalition_id, user_id, resource),
            )
        except Exception:
            db.execute("ROLLBACK TO SAVEPOINT personal_bal")


# Route from withdrawing from the bank
def withdraw_from_bank(coalition_id):
    cId = session["user_id"]

    with get_request_cursor() as db:
        guard = _require_coalition_member(
            db,
            cId,
            coalition_id,
            roles=["leader", "deputy_leader", "banker"],
        )
        if guard:
            return guard
        frozen = _ledger_bank_frozen(db, cId)
        if frozen:
            flash("Bank access is frozen while you are blockaded: " + str(frozen), "warning")
            return redirect(f"/coalition/{coalition_id}#bank")

        if get_coalition_settings(db, coalition_id)["bank_require_requests"]:
            flash(
                "Your coalition requires every withdrawal to go through a "
                "request. Use Request Withdrawal instead.",
                "warning",
            )
            return redirect(f"/coalition/{coalition_id}#bank")

    resources = ["money"] + variables.RESOURCES

    withdrew_resources = []

    for res in resources:
        try:
            resource = request.form.get(res)
        except (KeyError, AttributeError):
            resource = ""

        if resource is not None and resource != "":
            resource = resource.replace(",", "")
            try:
                amt = int(resource)
            except Exception:
                return error(400, f"Invalid amount for {res}")
            res_tuple = (res, amt)
            withdrew_resources.append(res_tuple)

    for resource in withdrew_resources:
        name = resource[0]
        amount = resource[1]

        if amount < 1:
            return error(400, "Amount must be at least 1")

        result = withdraw(name, amount, cId, coalition_id)
        # `withdraw` may return an error Response (via `error()`); if so,
        # propagate it to the client instead of silently continuing.
        if result is not None:
            return result

    _invalidate_bank_caches(coalition_id)
    return redirect(f"/coalition/{coalition_id}#bank")


# Route for members withdrawing from their personal deposited balance
def withdraw_personal_from_bank(coalition_id):
    cId = session["user_id"]

    with get_request_cursor() as db:
        guard = _require_coalition_member(db, cId, coalition_id)
        if guard:
            return guard
        frozen = _ledger_bank_frozen(db, cId)
        if frozen:
            flash("Bank access is frozen while you are blockaded: " + str(frozen), "warning")
            return redirect(f"/coalition/{coalition_id}#bank")

    resources = ["money"] + variables.RESOURCES
    withdrew_resources = []

    for res in resources:
        try:
            resource = request.form.get(res)
        except (KeyError, AttributeError):
            resource = ""

        if resource is not None and resource != "":
            resource = resource.replace(",", "").strip()
            if not resource:
                continue
            try:
                amt = int(resource)
            except Exception:
                return error(400, f"Invalid amount for {res}")
            if amt > 0:
                withdrew_resources.append((res, amt))

    if not withdrew_resources:
        flash("No resources specified to withdraw.", "warning")
        return redirect(f"/coalition/{coalition_id}#bank")

    with get_request_cursor() as db:
        for name, amount in withdrew_resources:
            if amount < 1:
                return error(400, "Amount must be at least 1")

            try:
                db.execute(
                    """
                    SELECT total_deposited, COALESCE(total_withdrawn, 0)
                    FROM col_bank_contributions
                    WHERE coalition_id = %s AND user_id = %s AND resource = %s
                    FOR UPDATE
                    """,
                    (coalition_id, cId, name),
                )
                row = db.fetchone()
            except Exception:
                rollback_db_cursor(db)
                row = None

            if not row:
                flash(f"You have no personal deposit of {name} to withdraw.", "warning")
                return redirect(f"/coalition/{coalition_id}#bank")

            deposited, withdrawn = row
            available = max(0, deposited - withdrawn)
            if amount > available:
                flash(
                    f"You can only withdraw up to your personal balance of {available:,} {name}.",
                    "warning",
                )
                return redirect(f"/coalition/{coalition_id}#bank")

            update_statement = f"UPDATE colBanks SET {name}={name}-%s WHERE colId=%s AND {name}>=%s RETURNING {name}"
            db.execute(update_statement, (amount, coalition_id, amount))
            b_row = db.fetchone()
            if not b_row:
                flash(f"The alliance bank does not have enough {name} in vault.", "warning")
                return redirect(f"/coalition/{coalition_id}#bank")

            db.execute(
                """
                UPDATE col_bank_contributions
                SET total_withdrawn = COALESCE(total_withdrawn, 0) + %s
                WHERE coalition_id = %s AND user_id = %s AND resource = %s
                """,
                (amount, coalition_id, cId, name),
            )

            if name == "money":
                ledger.credit_gold(db, cId, amount)
            else:
                db.execute(
                    "SELECT resource_id FROM resource_dictionary WHERE name = %s",
                    (name,),
                )
                res_row = db.fetchone()
                if not res_row:
                    return error(400, f"Invalid resource: {name}")

                ledger.credit_resources(db, cId, {name: amount})

            try:
                db.execute("SAVEPOINT txn_log")
                db.execute(
                    """
                    INSERT INTO col_bank_transactions
                        (coalition_id, user_id, actor_id, resource, amount, direction)
                    VALUES (%s, %s, %s, %s, %s, 'withdraw')
                    """,
                    (coalition_id, cId, cId, name, amount),
                )
            except Exception:
                db.execute("ROLLBACK TO SAVEPOINT txn_log")

    _invalidate_bank_caches(coalition_id)
    flash("Successfully withdrew from your personal bank account.", "success")
    return redirect(f"/coalition/{coalition_id}#bank")


# Member opt-in: keep my personal deposits out of reach of banker withdrawals.
# Acts only on the logged-in member's own row.
def set_deposit_protection_route(coalition_id):
    cId = session["user_id"]
    enabled = request.form.get("enabled") in ("on", "true", "1")

    with get_request_cursor() as db:
        guard = _require_coalition_member(db, cId, coalition_id)
        if guard:
            return guard
        saved = set_deposit_protection(db, coalition_id, cId, enabled)

    if not saved:
        flash("Deposit protection isn't available yet. Try again shortly.", "warning")
    else:
        flash(
            "Your personal deposits are now protected from banker withdrawals."
            if enabled
            else "Your personal deposits are no longer protected.",
            "success",
        )
    _invalidate_bank_caches(coalition_id)
    return redirect(f"/coalition/{coalition_id}#bank")


# Route for coalition leadership to adjust / deduct a member's personal bank balance
def adjust_personal_bank(coalition_id):
    cId = session["user_id"]

    with get_request_cursor() as db:
        guard = _require_coalition_member(
            db,
            cId,
            coalition_id,
            roles=["leader", "deputy_leader", "banker"],
        )
        if guard:
            return guard

        target_uid_raw = request.form.get("target_user_id")
        resource = request.form.get("resource", "").strip()
        action_type = request.form.get("action_type", "deduct").strip()
        amount_raw = (request.form.get("amount") or "").replace(",", "").strip()

        try:
            target_uid = int(target_uid_raw)
        except (TypeError, ValueError):
            flash("Invalid member selected.", "warning")
            return redirect(f"/coalition/{coalition_id}#bank")

        # Ensure target member is actually in the coalition
        db.execute(
            f"SELECT userid FROM {_members_tbl()} WHERE colid=%s AND userid=%s",
            (coalition_id, target_uid),
        )
        if not db.fetchone():
            flash("Target player is not a member of this coalition.", "warning")
            return redirect(f"/coalition/{coalition_id}#bank")

        _VALID_BANK_COLUMNS = frozenset(["money"] + variables.RESOURCES)
        if resource not in _VALID_BANK_COLUMNS:
            flash(f"Invalid resource: {resource}", "warning")
            return redirect(f"/coalition/{coalition_id}#bank")

        try:
            amount = int(amount_raw)
            if amount < 0:
                raise ValueError()
        except (TypeError, ValueError):
            flash("Amount must be a non-negative integer.", "warning")
            return redirect(f"/coalition/{coalition_id}#bank")

        db.execute("SELECT username FROM users WHERE id=%s", (target_uid,))
        urow = db.fetchone()
        target_username = urow[0] if urow else f"User {target_uid}"

        # Fetch current personal balance row with row lock
        db.execute(
            """
            SELECT total_deposited, COALESCE(total_withdrawn, 0)
            FROM col_bank_contributions
            WHERE coalition_id = %s AND user_id = %s AND resource = %s
            FOR UPDATE
            """,
            (coalition_id, target_uid, resource),
        )
        row = db.fetchone()
        deposited, withdrawn = row if row else (0, 0)
        current_available = max(0, deposited - withdrawn)

        if (
            (
                (action_type == "deduct" and amount > 0)
                or (action_type == "set" and amount < current_available)
            )
            and target_uid != cId
            and is_deposit_protected(db, coalition_id, target_uid)
        ):
            flash(
                f"{target_username} protected their personal deposits; "
                "their balance can't be reduced by others.",
                "warning",
            )
            return redirect(f"/coalition/{coalition_id}#bank")

        if action_type == "deduct":
            if amount > current_available:
                flash(
                    f"Cannot deduct {amount:,} {resource}; {target_username} only has {current_available:,} personal balance.",
                    "warning",
                )
                return redirect(f"/coalition/{coalition_id}#bank")
            new_available = current_available - amount
            diff = amount
        elif action_type == "set":
            new_available = amount
            diff = abs(new_available - current_available)
        else:
            flash("Invalid action type.", "warning")
            return redirect(f"/coalition/{coalition_id}#bank")

        if not row:
            if new_available > 0:
                db.execute(
                    """
                    INSERT INTO col_bank_contributions
                        (coalition_id, user_id, resource, total_deposited, total_withdrawn)
                    VALUES (%s, %s, %s, %s, 0)
                    """,
                    (coalition_id, target_uid, resource, new_available),
                )
        else:
            if new_available <= deposited:
                new_withdrawn = deposited - new_available
                db.execute(
                    """
                    UPDATE col_bank_contributions
                    SET total_withdrawn = %s
                    WHERE coalition_id = %s AND user_id = %s AND resource = %s
                    """,
                    (new_withdrawn, coalition_id, target_uid, resource),
                )
            else:
                db.execute(
                    """
                    UPDATE col_bank_contributions
                    SET total_deposited = %s, total_withdrawn = 0
                    WHERE coalition_id = %s AND user_id = %s AND resource = %s
                    """,
                    (new_available, coalition_id, target_uid, resource),
                )

        direction = "withdraw" if new_available < current_available else "deposit"
        try:
            db.execute("SAVEPOINT txn_log")
            db.execute(
                """
                INSERT INTO col_bank_transactions
                    (coalition_id, user_id, actor_id, resource, amount, direction, kind)
                VALUES (%s, %s, %s, %s, %s, %s, 'adjustment')
                """,
                (coalition_id, target_uid, cId, resource, diff, direction),
            )
        except Exception:
            db.execute("ROLLBACK TO SAVEPOINT txn_log")

    _invalidate_bank_caches(coalition_id)
    flash(
        f"Successfully updated {target_username}'s personal {resource} balance to {new_available:,}.",
        "success",
    )
    return redirect(f"/coalition/{coalition_id}#bank")


# Route for requesting a resource from the coalition bank
def request_from_bank(coalition_id):
    cId = session["user_id"]

    with get_request_cursor() as db:
        guard = _require_coalition_member(db, cId, coalition_id)
        if guard:
            return guard

        resources = ["money"] + variables.RESOURCES

        requested_resources = []

        for res in resources:
            try:
                resource = request.form.get(res)
            except (KeyError, AttributeError):
                resource = ""

            if resource is not None and resource != "":
                resource = resource.replace(",", "")
                try:
                    request_amount = int(resource)
                except (ValueError, TypeError):
                    return error(400, f"Invalid amount for {res}")
                if request_amount > 0:
                    res_tuple = (res, request_amount)
                    requested_resources.append(res_tuple)

        if not requested_resources:
            return error(400, "You must specify a resource and amount to request")

        for requested_resource in requested_resources:
            resource, amount = requested_resource
            try:
                db.execute(
                    "INSERT INTO colBanksRequests (reqId, colId, amount, resource) VALUES (%s, %s, %s, %s)",
                    (cId, coalition_id, amount, resource),
                )
            except Exception as e:
                current_app.logger.warning("colBanksRequests insert failed: %s", e)
                return error(
                    500, "Error submitting bank request; please try again or contact admins"
                )

    _invalidate_bank_caches(coalition_id)
    return redirect(f"/coalition/{coalition_id}#bank")


# Route for removing a request for a resource from the coalition bank
def remove_bank_request(bankId):
    cId = session["user_id"]

    with get_request_cursor() as db:
        db.execute(
            "SELECT colId FROM colBanksRequests WHERE id=(%s)",
            (bankId,),
        )
        row = db.fetchone()
        if not row:
            return error(400, "Bank request not found")
        coalition_id = row[0]

        # The requester can always cancel their own request; anyone else
        # needs a banking role.
        db.execute("SELECT reqId FROM colBanksRequests WHERE id=%s", (bankId,))
        req_row = db.fetchone()
        own_request = bool(req_row) and int(req_row[0]) == int(cId)

        guard = _require_coalition_member(
            db,
            cId,
            coalition_id,
            roles=None if own_request else ["leader", "deputy_leader", "banker"],
        )
        if guard:
            return guard

        db.execute("DELETE FROM colBanksRequests WHERE id=(%s)", (bankId,))

    _invalidate_bank_caches(coalition_id)
    return redirect(f"/coalition/{coalition_id}#bank")


# Route for accepting a bank request from the coalition bank
def accept_bank_request(bankId):
    """FIXED 2026-09-23: found live while auditing coalitions/ during the
    account cross-contamination investigation -- unrelated bug, real
    double-grant race. The initial SELECT had no row lock, and the request
    row was only deleted AFTER withdraw() succeeded -- if two bankers (or
    one banker double-clicking / two tabs) accepted the SAME bankId
    concurrently, both could read the row before either deleted it, and
    both withdraw() calls would succeed independently as long as the bank
    had enough funds for two payouts, crediting the requester twice for
    one request. FOR UPDATE here serializes concurrent accepts: the whole
    flow (read, withdraw, delete) runs in one request-scoped transaction
    (get_request_cursor reuses one connection per request), so a second
    accept blocks on this row lock until the first commits and deletes the
    row, then finds nothing -- same idiom as
    trade_agreements/repositories.py's lock_active_agreement().
    """
    cId = session["user_id"]

    with get_request_cursor() as db:
        db.execute(
            "SELECT colId, resource, amount, reqId FROM colBanksRequests WHERE id=(%s) FOR UPDATE",
            (bankId,),
        )
        result = db.fetchone()
        if not result:
            return error(400, "Bank request not found")

        coalition_id, resource, amount, user_id = result

        guard = _require_coalition_member(
            db,
            cId,
            coalition_id,
            roles=["leader", "deputy_leader", "banker"],
        )
        if guard:
            return guard

        if int(user_id) == int(cId) and not get_coalition_settings(
            db, coalition_id
        )["bank_self_approve"]:
            flash(
                "Your coalition doesn't let bankers approve their own "
                "withdrawal requests. Another banker has to approve it.",
                "warning",
            )
            return redirect(f"/coalition/{coalition_id}#bank")

        # Verify the requester is still in the coalition
        db.execute(f"SELECT role FROM {_members_tbl()} WHERE userid=%s AND colid=%s", (user_id, coalition_id))
        if not db.fetchone():
            # error() would roll the DELETE back (status >= 400 aborts the request
            # transaction) and the dead request would stay in the queue forever.
            db.execute("DELETE FROM colBanksRequests WHERE id=(%s)", (bankId,))
            flash(
                "That request was removed: the user who made it is no longer in "
                "the coalition.",
                "warning",
            )
            return redirect(f"/coalition/{coalition_id}#bank")

        result = withdraw(resource, amount, user_id, coalition_id, actor_id=cId)
        if result is not None:
            return result
        db.execute("DELETE FROM colBanksRequests WHERE id=(%s)", (bankId,))

    _invalidate_bank_caches(coalition_id)
    return redirect(f"/coalition/{coalition_id}#bank")


def set_tax_rate(coalition_id):
    """Set the alliance tax rate (0-20%) on members' gold income."""
    cId = session["user_id"]

    with get_request_cursor() as db:
        guard = _require_coalition_member(
            db,
            cId,
            coalition_id,
            roles=["leader", "deputy_leader", "tax_collector"],
        )
        if guard:
            return guard

        try:
            tax_rate = int(request.form.get("tax_rate", 0))
        except (ValueError, TypeError):
            return error(400, "Invalid tax rate")

        if tax_rate < 0 or tax_rate > 20:
            return error(400, "Tax rate must be between 0% and 20%")

        db.execute(
            "UPDATE colNames SET tax_rate = %s WHERE id = %s",
            (tax_rate, coalition_id),
        )

    return redirect(f"/coalition/{coalition_id}#tax")


# Route for offering another coalition a treaty
def offer_treaty():
    cId = session["user_id"]

    col2_name = (request.form.get("coalition_name") or "").strip()
    if col2_name == "":
        return error(400, "Please enter a coalition name")

    with get_request_cursor() as db:
        # Coalition names aren't normalized (mixed casing, stray whitespace),
        # and this field has no autocomplete, so match case/whitespace-
        # insensitively first, falling back to a substring search.
        db.execute("SELECT id FROM colNames WHERE TRIM(name) ILIKE %s", (col2_name,))
        row = db.fetchone()
        if not row:
            db.execute(
                "SELECT id, name FROM colNames WHERE name ILIKE %s LIMIT 2",
                (f"%{col2_name}%",),
            )
            matches = db.fetchall()
            if len(matches) == 1:
                row = matches[0]
            elif len(matches) > 1:
                return error(
                    400,
                    f"Multiple coalitions match '{col2_name}' — please enter the exact name",
                )
        if not row:
            return error(400, f"No such coalition: {col2_name}")
        col2_id = row[0]

        user_coalition = _coalition_id_for_user(db, cId)
        if not user_coalition:
            return _no_coalition_response()

        if col2_id == user_coalition:
            return error(400, "Cannot declare treaty on your own coalition")

        user_role = get_user_role(cId)

        if user_role not in ["leader", "deputy_leader", "foreign_ambassador"]:
            return error(400, "You aren't the leader of this coalition")

        treaty_name = request.form.get("treaty_name")
        if treaty_name == "":
            return error(400, "Please enter a treaty name")

        treaty_message = request.form.get("treaty_message")
        if treaty_message == "":
            return error(400, "Please enter a treaty description")
        try:
            db.execute(
                "INSERT INTO treaties (col1_id, col2_id, treaty_name, treaty_description) VALUES (%s, %s, %s, %s)",
                (user_coalition, col2_id, treaty_name, treaty_message),
            )
        except Exception:
            return error(
                400, "Error inserting into database. Please contact the website admins"
            )

    return redirect(f"/coalition/{user_coalition}#diplomacy")


# Route for accepting a treaty offer from another coalition
def accept_treaty(offer_id):
    cId = session["user_id"]

    offer_id = int(offer_id)

    with get_request_cursor() as db:
        user_coalition = _coalition_id_for_user(db, cId)
        if not user_coalition:
            return _no_coalition_response()

        db.execute(
            "SELECT id FROM treaties WHERE col2_id=%s AND id=%s",
            (user_coalition, offer_id),
        )
        row = db.fetchone()
        if not row:
            return error(400, "You do not have such an offer")
        permission_offer_id = row[0]

        if permission_offer_id != offer_id:
            return error(
                400,
                "You do not have an offer for this id. Please report this bug if you're using the web ui and not testing for permission vulns haha",
            )

        user_role = get_user_role(cId)

        if user_role not in ["leader", "deputy_leader", "foreign_ambassador"]:
            return error(400, "You aren't the leader of this coalition")

        db.execute(
            "UPDATE treaties SET status='Active' WHERE id=(%s) "
            "RETURNING col1_id, col2_id, treaty_name",
            (offer_id,),
        )
        treaty_row = db.fetchone()
        if treaty_row:
            col1_id, col2_id, treaty_name = treaty_row
            db.execute(
                "SELECT id, name FROM colNames WHERE id IN (%s, %s)",
                (col1_id, col2_id),
            )
            names = {row[0]: row[1] for row in db.fetchall()}
            from app_core.world_affairs.services import log_event
            log_event(
                db, "coalition_treaty",
                f"The {names.get(col1_id, 'Unknown')} and {names.get(col2_id, 'Unknown')} "
                f"coalitions signed a treaty: {treaty_name}.",
            )

    return redirect(f"/coalition/{user_coalition}#diplomacy")


# Route for breaking a treaty with another coalition
def break_treaty(offer_id):
    """FIXED 2026-09-23: found live while auditing coalitions/ during the
    account cross-contamination investigation -- unrelated bug, real
    broken access control. This deleted the treaty row by id alone, with
    no check that the treaty actually involved the caller's own
    coalition -- unlike accept_treaty, which correctly scopes its lookup
    to col2_id=user_coalition. Any leader/deputy_leader/foreign_ambassador
    of ANY coalition could break a treaty between two entirely unrelated
    coalitions just by guessing/enumerating offer_id. Now requires the
    treaty to have the caller's coalition as col1_id or col2_id.
    """
    cId = session["user_id"]

    with get_request_cursor() as db:
        user_coalition = _coalition_id_for_user(db, cId)
        if not user_coalition:
            return _no_coalition_response()

        user_role = get_user_role(cId)
        if user_role not in ["leader", "deputy_leader", "foreign_ambassador"]:
            return error(400, "You aren't the leader of this coalition")

        db.execute(
            "DELETE FROM treaties WHERE id=%s AND (col1_id=%s OR col2_id=%s) RETURNING id",
            (offer_id, user_coalition, user_coalition),
        )
        if not db.fetchone():
            return error(400, "You do not have such a treaty")

    return redirect(f"/coalition/{user_coalition}#diplomacy")


def decline_treaty(offer_id):
    """FIXED 2026-09-23: same missing-ownership-check bug as break_treaty
    (see its docstring) -- this let any qualifying-role user decline/
    delete ANY pending treaty offer by id, regardless of whether it
    involved their own coalition."""
    cId = session["user_id"]

    with get_request_cursor() as db:
        user_coalition = _coalition_id_for_user(db, cId)
        if not user_coalition:
            return _no_coalition_response()

        user_role = get_user_role(cId)
        if user_role not in ["leader", "deputy_leader", "foreign_ambassador"]:
            return error(400, "You aren't the leader of this coalition")

        db.execute(
            "DELETE FROM treaties WHERE id=%s AND (col1_id=%s OR col2_id=%s) RETURNING id",
            (offer_id, user_coalition, user_coalition),
        )
        if not db.fetchone():
            return error(400, "You do not have such a treaty")

    return redirect(f"/coalition/{user_coalition}#diplomacy")


def send_coalition_invite(nation_id):
    """Send an invitation to a player to join the user's coalition"""

    user_id = session["user_id"]

    with get_request_cursor() as db:
        coalition_id = _coalition_id_for_user(db, user_id)
        if not coalition_id:
            return _no_coalition_response()

        user_role = get_user_role(user_id)
        if user_role not in ["leader", "deputy_leader"]:
            return error(400, "Only leaders and deputies can send invitations")

        # Check that the target nation exists and is not already in the coalition
        db.execute(
            "SELECT id FROM users WHERE id=%s",
            (nation_id,),
        )
        if not db.fetchone():
            return error(404, "Nation not found")

        if blocks_interaction(db, user_id, nation_id):
            return error(403, UNTARGETABLE_MSG)

        # Check if target is already in a coalition
        db.execute(
            f"SELECT colid FROM {_members_tbl()} WHERE userid=%s",
            (nation_id,),
        )
        if db.fetchone():
            return error(400, "This nation is already in a coalition")

        # Check for duplicate pending invites
        db.execute(
            "SELECT id FROM coalition_invites WHERE coalition_id=%s AND invited_user_id=%s AND status='pending'",
            (coalition_id, nation_id),
        )
        if db.fetchone():
            return error(
                400, "You have already sent a pending invitation to this nation"
            )

        # Send the invite
        db.execute(
            "INSERT INTO coalition_invites (coalition_id, invited_user_id, invited_by_user_id) VALUES (%s, %s, %s)",
            (coalition_id, nation_id, user_id),
        )

    return redirect(f"/country/id={nation_id}")


def view_coalition_invites():
    """View incoming invitations for the current player"""
    user_id = session["user_id"]

    with get_request_cursor() as db:
        # Get pending invites for this user
        db.execute(
            """
            SELECT ci.id, ci.coalition_id, cn.name, u.username, ci.created_at
            FROM coalition_invites ci
            JOIN colNames cn ON cn.id = ci.coalition_id
            JOIN users u ON u.id = ci.invited_by_user_id
            WHERE ci.invited_user_id=%s AND ci.status='pending'
            ORDER BY ci.created_at DESC
            """,
            (user_id,),
        )
        incoming_invites = db.fetchall()

    template = "coalition_invites_v2.html" if is_theme_v2_enabled("coalition_invites") else "coalition_invites.html"
    return render_template(template, incoming_invites=incoming_invites)


def accept_coalition_invite(invite_id):
    """Accept a coalition invitation"""
    user_id = session["user_id"]

    with get_request_cursor() as db:
        # Get the invite
        db.execute(
            "SELECT coalition_id, invited_user_id FROM coalition_invites WHERE id=%s AND status='pending'",
            (invite_id,),
        )
        invite = db.fetchone()
        if not invite:
            return error(404, "Invitation not found or already processed")

        coalition_id, invited_user_id = invite
        if invited_user_id != user_id:
            return error(403, "This invitation is not for you")

        # Check if user is already in a coalition
        db.execute(
            f"SELECT colid FROM {_members_tbl()} WHERE userid=%s",
            (user_id,),
        )
        if db.fetchone():
            return error(400, "You are already in a coalition")

        # Check member limit
        db.execute(f"SELECT COUNT(*) FROM {_members_tbl()} WHERE colid=%s", (coalition_id,))
        if db.fetchone()[0] >= 15:
            return error(400, "This coalition has reached the maximum limit of 15 members")

        # Add user to coalition
        db.execute(
            f"INSERT INTO {_members_tbl()} (colid, userid, role) VALUES (%s, %s, %s)",
            (coalition_id, user_id, "member"),
        )

        # Mark invite as accepted
        db.execute(
            "UPDATE coalition_invites SET status='accepted' WHERE id=%s",
            (invite_id,),
        )

        # Notify leaders
        db.execute(
            f"SELECT userid FROM {_members_tbl()} WHERE colid=%s AND role IN ('leader', 'deputy_leader')",
            (coalition_id,),
        )
        leader_rows = db.fetchall()
        if leader_rows:
            db.execute("SELECT username FROM users WHERE id=%s", (user_id,))
            username_row = db.fetchone()
            username = username_row[0] if username_row else str(user_id)
            db.execute("SELECT name FROM colNames WHERE id=%s", (coalition_id,))
            coal_row = db.fetchone()
            coal_name = coal_row[0] if coal_row else f"Coalition {coalition_id}"
            notif = f"{username} accepted invitation to join {coal_name}"

            placeholders = ",".join(["(%s, %s, NOW())"] * len(leader_rows))
            values = []
            for leader_row in leader_rows:
                values.extend([leader_row[0], notif])
            db.execute(
                f"INSERT INTO news (destination_id, message, date) VALUES {placeholders}",
                values,
            )

    return redirect("/coalitions")


def reject_coalition_invite(invite_id):
    """Reject a coalition invitation"""
    user_id = session["user_id"]

    with get_request_cursor() as db:
        # Get the invite
        db.execute(
            "SELECT coalition_id, invited_user_id FROM coalition_invites WHERE id=%s AND status='pending'",
            (invite_id,),
        )
        invite = db.fetchone()
        if not invite:
            return error(404, "Invitation not found or already processed")

        coalition_id, invited_user_id = invite
        if invited_user_id != user_id:
            return error(403, "This invitation is not for you")

        # Mark invite as rejected
        db.execute(
            "UPDATE coalition_invites SET status='rejected' WHERE id=%s",
            (invite_id,),
        )

    return redirect("/coalitions")


def revoke_coalition_invite(invite_id):
    """Revoke a sent invitation (leaders/deputies only)"""
    user_id = session["user_id"]

    with get_request_cursor() as db:
        # Check if user is leader/deputy
        db.execute(
            f"SELECT colid, role FROM {_members_tbl()} WHERE userid=%s",
            (user_id,),
        )
        my_coalition = db.fetchone()
        if not my_coalition or my_coalition[1] not in ["leader", "deputy_leader"]:
            return error(403, "Only leaders can revoke invitations")

        coalition_id = my_coalition[0]

        # Get the invite
        db.execute(
            "SELECT id FROM coalition_invites WHERE id=%s AND coalition_id=%s AND status='pending'",
            (invite_id, coalition_id),
        )
        if not db.fetchone():
            return error(404, "Invitation not found")

        # Mark invite as revoked
        db.execute(
            "UPDATE coalition_invites SET status='revoked' WHERE id=%s",
            (invite_id,),
        )

    return redirect("/my_coalition")


def view_outgoing_invites():
    """View outgoing invitations sent by leaders/deputies"""
    user_id = session["user_id"]

    with get_request_cursor() as db:
        # Check if user is leader/deputy
        db.execute(
            f"SELECT colid, role FROM {_members_tbl()} WHERE userid=%s",
            (user_id,),
        )
        my_coalition = db.fetchone()
        if not my_coalition or my_coalition[1] not in ["leader", "deputy_leader"]:
            return error(403, "Only leaders can view outgoing invitations")

        coalition_id = my_coalition[0]

        # Get pending outgoing invites
        db.execute(
            """
            SELECT ci.id, ci.invited_user_id, u.username, ci.created_at, ci.status
            FROM coalition_invites ci
            JOIN users u ON u.id = ci.invited_user_id
            WHERE ci.coalition_id=%s
            ORDER BY ci.created_at DESC
            """,
            (coalition_id,),
        )
        outgoing_invites = db.fetchall()

    return render_template(
        "coalition_outgoing_invites.html", outgoing_invites=outgoing_invites
    )


def _coalition_crawler_preview(coalition_id):
    from flask import abort, url_for
    from app_core.social_cards.routes import _fetch_coalition_header, render_preview_page

    data = _fetch_coalition_header(int(coalition_id))
    if data is None:
        abort(404)
    title = f"{data['name']} · Affairs and Order"
    description = (
        f"{data['name']} — {data['members_count']} member nation"
        f"{'s' if data['members_count'] != 1 else ''} · {data['total_population']:,} total population"
    )
    image_url = url_for("social_cards.coalition_card", coalition_id=int(coalition_id), _external=True)
    return render_preview_page(title, description, image_url)


def _leader_guard(db, user_id, coalition_id):
    return _require_coalition_member(db, user_id, coalition_id, roles=["leader"])


# Leader-only coalition settings: build-sharing default, accountable banking,
# and who can see what (luciuskonst's Coalition QOL wishlist, 2026-09-26).
def update_coalition_settings(coalition_id):
    cId = session["user_id"]
    form = request.form

    with get_request_cursor() as db:
        guard = _leader_guard(db, cId, coalition_id)
        if guard:
            return guard

        before = get_coalition_settings(db, coalition_id)

        share_default = form.get("share_builds_default") == "on"
        require_requests = form.get("bank_require_requests") == "on"
        self_approve = form.get("bank_self_approve") == "on"

        info_access = {}
        for key in INFO_ACCESS_LABELS:
            roles = [r for r in form.getlist(f"access_{key}") if r in COALITION_ROLES]
            if "leader" not in roles:
                roles.append("leader")
            info_access[key] = sorted(roles, key=COALITION_ROLES.index)

        db.execute(
            "UPDATE colNames SET share_builds_default=%s, bank_require_requests=%s, "
            "bank_self_approve=%s, info_access=%s::jsonb WHERE id=%s",
            (
                share_default,
                require_requests,
                self_approve,
                json.dumps(info_access),
                coalition_id,
            ),
        )

        # Turning the sharing default on changes what members who never made
        # a choice are sharing, so tell them and how to opt out.
        if share_default and not before["share_builds_default"]:
            db.execute(
                f"""
                SELECT m.userid FROM {_members_tbl()} m
                JOIN users u ON u.id = m.userid
                WHERE m.colid = %s AND m.userid <> %s
                  AND NOT u.coalition_builds_choice_set
                """,
                (coalition_id, cId),
            )
            affected = [r[0] for r in db.fetchall()]
            if affected:
                message = (
                    "Your coalition leader turned on Share Build Access by default. "
                    "Coalition roles your leader picks can now plan builds in your "
                    "provinces and see your Revenue breakdown. You can turn this "
                    "off any time from the General tab on your coalition page."
                )
                db.executemany(
                    "INSERT INTO news (destination_id, message) VALUES (%s, %s)",
                    [(uid, message) for uid in affected],
                )

    _invalidate_bank_caches(coalition_id)
    flash("Coalition settings saved.")
    return redirect(f"/coalition/{coalition_id}#settings")


# Leader-only: rename the coalition's roles (display names only).
def update_role_names(coalition_id):
    cId = session["user_id"]

    with get_request_cursor() as db:
        guard = _leader_guard(db, cId, coalition_id)
        if guard:
            return guard

        for role in COALITION_ROLES:
            raw = request.form.get(f"role_{role}")
            if raw is None:
                continue
            name = " ".join(raw.split())[:ROLE_LABEL_MAX_LEN]
            if not name or name == DEFAULT_ROLE_LABELS[role]:
                db.execute(
                    "DELETE FROM col_role_names WHERE coalition_id=%s AND role=%s",
                    (coalition_id, role),
                )
            else:
                db.execute(
                    """
                    INSERT INTO col_role_names (coalition_id, role, display_name)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (coalition_id, role)
                    DO UPDATE SET display_name = EXCLUDED.display_name
                    """,
                    (coalition_id, role, name),
                )

    _invalidate_bank_caches(coalition_id)
    flash("Role names saved.")
    return redirect(f"/coalition/{coalition_id}#settings")


def _bank_log_access(db, user_id, coalition_id, kind):
    """(error_response, only_user_id) for viewing/exporting a bank log."""
    members_tbl = _coalition_members_sql()
    if not members_tbl:
        return error(500, "Coalition system unavailable"), None
    db.execute(
        f"SELECT role FROM {members_tbl} WHERE userid=%s AND colid=%s",
        (user_id, coalition_id),
    )
    row = db.fetchone()
    if not row:
        return error(400, "You are not in this coalition"), None
    role = row[0]
    settings = get_coalition_settings(db, coalition_id)
    if kind == "tax":
        if not role_can_see(settings, "tax_logs", role):
            return error(403, "Your coalition doesn't let your role see the tax log"), None
        return None, None
    return None, (None if role_can_see(settings, "bank_logs", role) else user_id)


def _bank_log_kind():
    kind = request.args.get("kind", "bank")
    return kind if kind in BANK_LOG_KINDS else "bank"


# Full, paginated bank / tax log (the coalition page only shows the latest 50).
def bank_log(coalition_id):
    cId = session["user_id"]
    kind = _bank_log_kind()
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1

    with get_request_cursor() as db:
        denied, only_user_id = _bank_log_access(db, cId, coalition_id, kind)
        if denied:
            return denied
        db.execute("SELECT name FROM colNames WHERE id=%s", (coalition_id,))
        name_row = db.fetchone()
        view = _tax_log_view() if kind == "tax" else None
        if view == "daily":
            rows = _fetch_tax_rollup(
                db,
                coalition_id,
                limit=FULL_LOG_PAGE_SIZE + 1,
                offset=(page - 1) * FULL_LOG_PAGE_SIZE,
            )
        else:
            rows = _fetch_bank_log(
                db,
                coalition_id,
                kind,
                only_user_id,
                limit=FULL_LOG_PAGE_SIZE + 1,
                offset=(page - 1) * FULL_LOG_PAGE_SIZE,
            )

    has_next = len(rows) > FULL_LOG_PAGE_SIZE
    return render_template(
        "coalition_bank_log.html",
        colId=coalition_id,
        coalition_name=name_row[0] if name_row else "Coalition",
        kind=kind,
        view=view,
        rows=rows[:FULL_LOG_PAGE_SIZE],
        page=page,
        has_next=has_next,
        own_only=only_user_id is not None,
    )


# CSV export of a bank / tax log, so bankers can stop copy-pasting.
def bank_log_csv(coalition_id):
    cId = session["user_id"]
    kind = _bank_log_kind()

    with get_request_cursor() as db:
        denied, only_user_id = _bank_log_access(db, cId, coalition_id, kind)
        if denied:
            return denied
        view = _tax_log_view() if kind == "tax" else None
        if view == "daily":
            rows = _fetch_tax_rollup(db, coalition_id, limit=CSV_EXPORT_MAX_ROWS)
        else:
            rows = _fetch_bank_log(
                db, coalition_id, kind, only_user_id, limit=CSV_EXPORT_MAX_ROWS
            )

    if view == "daily":
        return _tax_rollup_csv(coalition_id, rows)

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(
        ["time_utc", "type", "member", "member_id", "resource", "amount", "by", "by_id"]
    )
    for created_at, uname, uid, actor_uname, actor_id, direction, res, amt in rows:
        if kind == "tax":
            row_type = "tax"
            res = "money"
        else:
            row_type = direction
        writer.writerow(
            [
                created_at.strftime("%Y-%m-%d %H:%M:%S") if created_at else "",
                row_type,
                _csv_safe(uname),
                uid,
                res,
                amt,
                _csv_safe(actor_uname),
                actor_id,
            ]
        )

    filename = f"coalition_{int(coalition_id)}_{kind}_log.csv"
    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def _tax_rollup_csv(coalition_id, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["date_utc", "type", "member", "member_id", "resource", "amount", "payments"])
    for day, uname, uid, total, payments in rows:
        writer.writerow(
            [day.isoformat(), "tax", _csv_safe(uname), uid, "money", total, payments]
        )
    filename = f"coalition_{int(coalition_id)}_tax_daily.csv"
    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def _csv_safe(value):
    """Stop spreadsheet formula injection via usernames (=, +, -, @ prefixes)."""
    value = "" if value is None else str(value)
    if value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


# A sharing member's Revenue breakdown, for roles the coalition allows.
def member_revenue(coalition_id, member_id):
    cId = session["user_id"]

    with get_request_cursor() as db:
        guard = _require_coalition_member(db, cId, coalition_id)
        if guard:
            return guard
        members_tbl = _members_tbl()
        db.execute(
            f"SELECT u.username FROM {members_tbl} m JOIN users u ON u.id = m.userid "
            "WHERE m.userid=%s AND m.colid=%s",
            (member_id, coalition_id),
        )
        member_row = db.fetchone()
        if not member_row:
            return error(404, "That nation isn't in this coalition")
        if not can_view_member_revenue(db, cId, member_id):
            return error(
                403,
                "That member isn't sharing with the coalition, or your role "
                "can't view member revenue.",
            )
        from countries import get_revenue

        revenue = get_revenue(int(member_id), db=db)

    resources = ["money"] + list(variables.RESOURCES)
    rows = [
        (
            res,
            (revenue.get("gross") or {}).get(res, 0) or 0,
            (revenue.get("net") or {}).get(res, 0) or 0,
        )
        for res in resources
    ]
    return render_template(
        "coalition_member_revenue.html",
        colId=coalition_id,
        member_id=member_id,
        member_name=member_row[0],
        rows=rows,
        coalition_tax=revenue.get("coalition_tax", 0) or 0,
    )


def embargo_coalition(coalition_id):
    """Place a coalition-level embargo on target coalition_id."""
    cId = session["user_id"]
    try:
        target_id = int(coalition_id)
    except (ValueError, TypeError):
        return error(400, "Invalid coalition ID")

    with get_request_cursor() as db:
        user_coalition = _coalition_id_for_user(db, cId)
        if not user_coalition:
            return _no_coalition_response()

        if user_coalition == target_id:
            return error(400, "You cannot embargo your own coalition")

        user_role = get_user_role(cId)
        if user_role not in ["leader", "deputy_leader", "foreign_ambassador"]:
            return error(403, "Only coalition leadership can enact a coalition embargo")

        db.execute("SELECT name FROM colNames WHERE id=%s", (target_id,))
        target_row = db.fetchone()
        if not target_row:
            return error(404, "Target coalition does not exist")
        target_name = target_row[0]

        db.execute("SELECT name FROM colNames WHERE id=%s", (user_coalition,))
        user_col_row = db.fetchone()
        user_col_name = user_col_row[0] if user_col_row else f"Coalition {user_coalition}"

        add_coalition_embargo(db, user_coalition, target_id, cId)

        post_coalition_members_news(
            db,
            user_coalition,
            f"Your coalition ({user_col_name}) has placed a trade embargo on {target_name}.",
        )
        post_coalition_members_news(
            db,
            target_id,
            f"{user_col_name} has placed a trade embargo on your coalition ({target_name}).",
        )

        from app_core.world_affairs.services import log_event
        log_event(
            db,
            "coalition_embargo",
            f"The {user_col_name} coalition has placed a trade embargo on the {target_name} coalition.",
        )

    flash(f"Trade embargo placed on {target_name}.")
    return redirect(f"/coalition/{target_id}#actions")


def lift_coalition_embargo(coalition_id):
    """Lift an existing coalition-level embargo on target coalition_id."""
    cId = session["user_id"]
    try:
        target_id = int(coalition_id)
    except (ValueError, TypeError):
        return error(400, "Invalid coalition ID")

    with get_request_cursor() as db:
        user_coalition = _coalition_id_for_user(db, cId)
        if not user_coalition:
            return _no_coalition_response()

        user_role = get_user_role(cId)
        if user_role not in ["leader", "deputy_leader", "foreign_ambassador"]:
            return error(403, "Only coalition leadership can lift a coalition embargo")

        db.execute("SELECT name FROM colNames WHERE id=%s", (target_id,))
        target_row = db.fetchone()
        if not target_row:
            return error(404, "Target coalition does not exist")
        target_name = target_row[0]

        db.execute("SELECT name FROM colNames WHERE id=%s", (user_coalition,))
        user_col_row = db.fetchone()
        user_col_name = user_col_row[0] if user_col_row else f"Coalition {user_coalition}"

        remove_coalition_embargo(db, user_coalition, target_id)

        post_coalition_members_news(
            db,
            user_coalition,
            f"Your coalition ({user_col_name}) has lifted its trade embargo on {target_name}.",
        )
        post_coalition_members_news(
            db,
            target_id,
            f"{user_col_name} has lifted its trade embargo on your coalition ({target_name}).",
        )

        from app_core.world_affairs.services import log_event
        log_event(
            db,
            "coalition_embargo_lifted",
            f"The {user_col_name} coalition has lifted its trade embargo on the {target_name} coalition.",
        )

    flash(f"Trade embargo lifted on {target_name}.")
    referer = request.referrer or ""
    if f"/coalition/{user_coalition}" in referer or "/my_coalition" in referer:
        return redirect(f"/coalition/{user_coalition}#actions")
    return redirect(f"/coalition/{target_id}#actions")


def register_coalitions_routes(app_instance):
    """Register all coalition routes after app initialization to avoid circular imports"""

    # Apply login_required and cache_response decorators to read-heavy routes.
    # coalition_wrapped: the crawler-preview decorator must be OUTERMOST (run
    # before cache_response) — cache_response's cache key is "anon" for every
    # anonymous request regardless of crawler-or-not, so if it wrapped the
    # crawler branch too, whichever anonymous request type happened to land
    # first within the 30s TTL would get served to the other type as well.
    coalition_wrapped = login_required_or_crawler_preview(_coalition_crawler_preview)(
        cache_response(ttl_seconds=30)(coalition)
    )
    establish_coalition_wrapped = login_required(establish_coalition)
    coalitions_wrapped = cache_response(ttl_seconds=60)(login_required(coalitions))
    join_col_wrapped = login_required(join_col)
    leave_col_wrapped = login_required(leave_col)
    my_coalition_wrapped = cache_response(ttl_seconds=30)(login_required(my_coalition))
    toggle_build_sharing_wrapped = login_required(
        require_post_origin(toggle_build_sharing)
    )
    give_position_wrapped = login_required(give_position)
    adding_wrapped = login_required(adding)
    removing_requests_wrapped = login_required(removing_requests)
    delete_coalition_wrapped = login_required(delete_coalition)
    update_col_info_wrapped = login_required(update_col_info)
    deposit_into_bank_wrapped = login_required(require_post_origin(deposit_into_bank))
    withdraw_from_bank_wrapped = login_required(require_post_origin(withdraw_from_bank))
    withdraw_personal_from_bank_wrapped = login_required(
        require_post_origin(withdraw_personal_from_bank)
    )
    adjust_personal_bank_wrapped = login_required(
        require_post_origin(adjust_personal_bank)
    )
    request_from_bank_wrapped = login_required(require_post_origin(request_from_bank))
    remove_bank_request_wrapped = login_required(require_post_origin(remove_bank_request))
    accept_bank_request_wrapped = login_required(require_post_origin(accept_bank_request))
    set_tax_rate_wrapped = login_required(set_tax_rate)
    update_coalition_settings_wrapped = login_required(
        require_post_origin(update_coalition_settings)
    )
    update_role_names_wrapped = login_required(require_post_origin(update_role_names))
    bank_log_wrapped = login_required(bank_log)
    bank_log_csv_wrapped = login_required(bank_log_csv)
    member_revenue_wrapped = login_required(member_revenue)
    offer_treaty_wrapped = login_required(offer_treaty)
    accept_treaty_wrapped = login_required(accept_treaty)
    break_treaty_wrapped = login_required(break_treaty)
    decline_treaty_wrapped = login_required(decline_treaty)

    # Register all coalition routes
    app_instance.add_url_rule(
        "/coalition/<coalition_id>", view_func=coalition_wrapped, methods=["GET"]
    )

    send_coalition_invite_wrapped = login_required(send_coalition_invite)
    view_coalition_invites_wrapped = login_required(view_coalition_invites)
    accept_coalition_invite_wrapped = login_required(accept_coalition_invite)
    reject_coalition_invite_wrapped = login_required(reject_coalition_invite)
    revoke_coalition_invite_wrapped = login_required(revoke_coalition_invite)
    view_outgoing_invites_wrapped = login_required(view_outgoing_invites)
    app_instance.add_url_rule(
        "/nation/<nation_id>/invite",
        view_func=send_coalition_invite_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/coalition_invites",
        view_func=view_coalition_invites_wrapped,
        methods=["GET"],
    )
    app_instance.add_url_rule(
        "/coalition_invite/<invite_id>/accept",
        view_func=accept_coalition_invite_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/coalition_invite/<invite_id>/reject",
        view_func=reject_coalition_invite_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/coalition_invite/<invite_id>/revoke",
        view_func=revoke_coalition_invite_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/outgoing_invites",
        view_func=view_outgoing_invites_wrapped,
        methods=["GET"],
    )
    app_instance.add_url_rule(
        "/establish_coalition",
        view_func=establish_coalition_wrapped,
        methods=["GET", "POST"],
    )
    app_instance.add_url_rule(
        "/coalitions", view_func=coalitions_wrapped, methods=["GET"]
    )
    app_instance.add_url_rule(
        "/join/<coalition_id>", view_func=join_col_wrapped, methods=["POST"]
    )
    app_instance.add_url_rule(
        "/leave/<coalition_id>", view_func=leave_col_wrapped, methods=["POST"]
    )
    app_instance.add_url_rule(
        "/my_coalition", view_func=my_coalition_wrapped, methods=["GET"]
    )
    app_instance.add_url_rule(
        "/coalition/build-sharing",
        view_func=toggle_build_sharing_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/give_position", view_func=give_position_wrapped, methods=["POST"]
    )
    app_instance.add_url_rule("/add/<uId>", view_func=adding_wrapped, methods=["POST"])
    app_instance.add_url_rule(
        "/remove/<uId>", view_func=removing_requests_wrapped, methods=["POST"]
    )
    app_instance.add_url_rule(
        "/delete_coalition/<coalition_id>",
        view_func=delete_coalition_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/update_col_info/<coalition_id>",
        view_func=update_col_info_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/deposit_into_bank/<coalition_id>",
        view_func=deposit_into_bank_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/withdraw_from_bank/<coalition_id>",
        view_func=withdraw_from_bank_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/withdraw_personal_from_bank/<coalition_id>",
        view_func=withdraw_personal_from_bank_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/coalition/<int:coalition_id>/deposit_protection",
        view_func=login_required(set_deposit_protection_route),
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/adjust_personal_bank/<coalition_id>",
        view_func=adjust_personal_bank_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/request_from_bank/<coalition_id>",
        view_func=request_from_bank_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/remove_bank_request/<bankId>",
        view_func=remove_bank_request_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/accept_bank_request/<bankId>",
        view_func=accept_bank_request_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/set_tax_rate/<coalition_id>",
        view_func=set_tax_rate_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/coalition/<int:coalition_id>/settings",
        view_func=update_coalition_settings_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/coalition/<int:coalition_id>/role_names",
        view_func=update_role_names_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/coalition/<int:coalition_id>/bank_log",
        view_func=bank_log_wrapped,
        methods=["GET"],
    )
    app_instance.add_url_rule(
        "/coalition/<int:coalition_id>/bank_log.csv",
        view_func=bank_log_csv_wrapped,
        methods=["GET"],
    )
    app_instance.add_url_rule(
        "/coalition/<int:coalition_id>/member/<int:member_id>/revenue",
        view_func=member_revenue_wrapped,
        methods=["GET"],
    )
    app_instance.add_url_rule(
        "/offer_treaty", view_func=offer_treaty_wrapped, methods=["POST"]
    )
    app_instance.add_url_rule(
        "/accept_treaty/<offer_id>", view_func=accept_treaty_wrapped, methods=["POST"]
    )
    app_instance.add_url_rule(
        "/break_treaty/<offer_id>", view_func=break_treaty_wrapped, methods=["POST"]
    )
    app_instance.add_url_rule(
        "/decline_treaty/<offer_id>", view_func=decline_treaty_wrapped, methods=["POST"]
    )
    embargo_coalition_wrapped = login_required(require_post_origin(embargo_coalition))
    lift_coalition_embargo_wrapped = login_required(require_post_origin(lift_coalition_embargo))
    app_instance.add_url_rule(
        "/coalition/<int:coalition_id>/embargo",
        view_func=embargo_coalition_wrapped,
        methods=["POST"],
    )
    app_instance.add_url_rule(
        "/coalition/<int:coalition_id>/lift_embargo",
        view_func=lift_coalition_embargo_wrapped,
        methods=["POST"],
    )
