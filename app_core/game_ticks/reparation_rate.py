"""Daily war reparation rate (feature flag ``war_reparations_slow``, ships OFF).

After a morale-break win the winner takes a share of each of the loser's resources every
day for 7 days. Today 20% (Raze 5%): with the one-time spoils the loser is down about 83%
after a week. Flag ON: 5% for every war type, about 44% after a week (simulation).

Flag OFF: nothing changes. Rollback: switch the flag off at /admin/flags.
"""

from __future__ import annotations

from app_core.feature_flags import is_on

FLAG = "war_reparations_slow"

DAILY_RATE = 1 / 5
RAZE_RATE = 1 / 20
SLOW_RATE = 1 / 20


def enabled(user_id=None) -> bool:
    """True when reparations are slowed. Unreadable flag = off."""
    try:
        return is_on(FLAG, user_id)
    except Exception:
        return False


def daily_rate(war_type, loser_id=None) -> float:
    """Share of each resource the loser pays per day."""
    if war_type == "Raze":
        return RAZE_RATE
    return SLOW_RATE if enabled(loser_id) else DAILY_RATE
