"""ICBM strikes cost action points (feature flag ``icbm_action_points``, ships OFF).

Problem: every other attack spends action points, but an ICBM strike spends none, so a
nation can fire strikes back to back with all its pools empty.

Flag ON: each ICBM strike (however many missiles) costs ICBM_AP_COST points from the
ICBM_AP_BRANCH pool. Air, like the strategic airstrike and the drone strike. The points
are taken in the same transaction as the replay guard, so a refused strike costs nothing.

Flag OFF: nothing changes. Rollback: switch the flag off at /admin/flags.
"""

from __future__ import annotations

from app_core.feature_flags import is_on

FLAG = "icbm_action_points"

ICBM_AP_COST = 3  # same as a normal ground, air or naval attack
ICBM_AP_BRANCH = "air"


def enabled(user_id=None) -> bool:
    """True when ICBM strikes cost action points. Unreadable flag = off."""
    try:
        return is_on(FLAG, user_id)
    except Exception:
        return False


def refund(db, war_id: int, user_id: int) -> None:
    """Give the points back when the strike was refused after they were taken."""
    from wars.action_points import (
        AP_MAX,
        get_combatant_role,
        war_combat_columns_exist,
    )

    if not war_combat_columns_exist(db):
        return
    role = get_combatant_role(db, war_id, user_id)
    if not role:
        return
    col = f"{role}_{ICBM_AP_BRANCH}_ap"
    db.execute(
        f"UPDATE wars SET {col} = LEAST(%s, {col} + %s) WHERE id = %s",
        (AP_MAX, ICBM_AP_COST, war_id),
    )
