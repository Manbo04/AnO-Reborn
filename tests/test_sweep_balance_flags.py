"""Three balance fixes, each behind its own flag (all ship OFF):
iron_dome_per_projectile, icbm_action_points, war_reparations_slow.

Every behaviour is checked with its flag off (today) and on.
"""

import os
import random

import pytest

from app_core.game_ticks import reparation_rate
from app_core.military import iron_dome
from wars import icbm_action_points

pytestmark = pytest.mark.no_server

FLAGS = {
    "iron_dome_per_projectile": (iron_dome, "per_projectile_enabled"),
    "icbm_action_points": (icbm_action_points, "enabled"),
    "war_reparations_slow": (reparation_rate, "enabled"),
}

needs_db = pytest.mark.skipif(
    not os.getenv("DATABASE_URL") or bool(os.getenv("DATABASE_PUBLIC_URL")),
    reason="Needs a LOCAL Postgres in DATABASE_URL (and no DATABASE_PUBLIC_URL)",
)


@pytest.mark.parametrize("key", FLAGS)
def test_flag_key_and_fail_safe(monkeypatch, key):
    module, name = FLAGS[key]
    seen = []
    monkeypatch.setattr(module, "is_on", lambda k, *a, **kw: seen.append(k) or True)
    assert getattr(module, name)(1) is True and seen == [key]

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(module, "is_on", boom)
    assert getattr(module, name)(1) is False


@needs_db
@pytest.mark.parametrize("key", FLAGS)
def test_migration_creates_the_flag_off(key):
    from database import get_db_connection

    with get_db_connection() as conn:
        db = conn.cursor()
        db.execute(
            "SELECT enabled, rollback_trigger FROM feature_flags WHERE key = %s", (key,)
        )
        enabled, trigger = db.fetchone()
    assert enabled is False and trigger


# ------------------------------------------------------------------ iron dome
def _roll(monkeypatch, on, count, pct, rng=None):
    from wars import air_defense

    monkeypatch.setattr(iron_dome, "per_projectile_enabled", lambda *a: on)
    monkeypatch.setattr(iron_dome, "province_domes", lambda db, p: 5)
    monkeypatch.setattr(iron_dome, "has_star_wars", lambda db, u: False)
    monkeypatch.setattr(
        air_defense, "calculate_iron_dome_interception", lambda *a, **k: pct
    )
    return iron_dome.roll_intercepts(None, 1, count, "nukes", province_id=1, rng=rng)


@pytest.mark.parametrize(
    "count,pct,expected",
    [(1, 0.46, 0), (1, 0.5, 0), (1, 0.57, 1), (10, 0.46, 5), (0, 0.9, 0)],
)
def test_dome_flag_off_rounds_the_whole_salvo(monkeypatch, count, pct, expected):
    assert _roll(monkeypatch, False, count, pct) == expected


@pytest.mark.parametrize("pct", [0.1, 0.46, 0.57])
def test_dome_flag_on_single_warhead_is_a_real_roll(monkeypatch, pct):
    rng = random.Random(7)
    hits = [_roll(monkeypatch, True, 1, pct, rng=rng) for _ in range(4000)]
    assert set(hits) == {0, 1}
    assert abs(sum(hits) / len(hits) - pct) < 0.03


def test_dome_flag_on_never_exceeds_the_salvo_and_averages_the_chance(monkeypatch):
    rng = random.Random(3)
    for count in (1, 5, 100, iron_dome.MAX_SINGLE_ROLLS + 1, 5_000_000):
        got = _roll(monkeypatch, True, count, 0.46, rng=rng)
        assert 0 <= got <= count
        if count >= 100:
            assert abs(got / count - 0.46) < 0.2
    assert _roll(monkeypatch, True, 50, 0.0, rng=rng) == 0
    assert _roll(monkeypatch, True, 0, 0.9, rng=rng) == 0


# ------------------------------------------------------------------ reparations
@pytest.mark.parametrize(
    "on,war_type,rate",
    [
        (False, "Sustained", 1 / 5),
        (False, "Loot", 1 / 5),
        (False, "Raze", 1 / 20),
        (True, "Sustained", 1 / 20),
        (True, "Loot", 1 / 20),
        (True, "Raze", 1 / 20),
    ],
)
def test_daily_rate(monkeypatch, on, war_type, rate):
    monkeypatch.setattr(reparation_rate, "enabled", lambda *a: on)
    assert reparation_rate.daily_rate(war_type, 1) == rate


@needs_db
@pytest.mark.parametrize(
    "on,war_type,taken",
    [(False, "Sustained", 200), (True, "Sustained", 50), (True, "Raze", 50)],
)
def test_reparation_tick_moves_the_right_amount(
    truce, monkeypatch, on, war_type, taken
):
    from app_core.game_ticks.taxes import war_reparation_tax
    from database import get_db_connection
    from tests.test_war_reparations import _lumber

    monkeypatch.setattr(reparation_rate, "enabled", lambda *a: on)
    winner, loser = truce(war_type)
    war_reparation_tax()
    with get_db_connection() as conn:
        db = conn.cursor()
        assert _lumber(db, loser) == 1000 - taken
        assert _lumber(db, winner) == taken


from tests.test_war_reparations import truce  # noqa: E402,F401  (fixture)


# ------------------------------------------------------------------ ICBM action points
@pytest.fixture
def icbm_war(monkeypatch):
    """A (3 ICBMs) at war with B (soldiers, one province)."""
    from app_core import missile_pause
    from database import get_db_connection
    from tests.test_airstrike_limits import _cleanup
    from tests.test_nuclear_strike import _mk_user

    monkeypatch.setattr(missile_pause, "paused", lambda user_id=None: False)
    with get_db_connection() as conn:
        db = conn.cursor()
        a, _, _ = _mk_user(db, "ia", 1_000_000)
        b, _, _ = _mk_user(db, "ib", 1_000_000)
        for uid, name, qty in ((a, "icbms", 3), (b, "soldiers", 100_000)):
            db.execute(
                "INSERT INTO user_military (user_id, unit_id, quantity) "
                "SELECT %s, unit_id, %s FROM unit_dictionary WHERE name = %s",
                (uid, qty, name),
            )
        db.execute(
            "INSERT INTO wars (attacker, defender, war_type, agressor_message, "
            "start_date, last_visited) VALUES (%s, %s, 'Sustained', 'test', "
            "extract(epoch from now()), extract(epoch from now())) RETURNING id",
            (a, b),
        )
        war_id = db.fetchone()[0]
        conn.commit()
    yield {"a": a, "b": b, "war": war_id}
    _cleanup([a, b])


def _set_ap(war, air):
    from database import get_db_connection

    with get_db_connection() as conn:
        conn.cursor().execute(
            "UPDATE wars SET attacker_air_ap = %s, attacker_ground_ap = 6, "
            "attacker_naval_ap = 6 WHERE id = %s",
            (air, war["war"]),
        )
        conn.commit()


def _war_state(war):
    from database import get_db_connection

    with get_db_connection() as conn:
        db = conn.cursor()
        db.execute(
            "SELECT attacker_air_ap, attacker_ground_ap, attacker_naval_ap, "
            "last_attack_resolved_at FROM wars WHERE id = %s",
            (war["war"],),
        )
        air, ground, naval, resolved = db.fetchone()
        db.execute(
            "SELECT um.quantity FROM user_military um JOIN unit_dictionary ud "
            "ON ud.unit_id = um.unit_id WHERE um.user_id = %s AND ud.name = 'icbms'",
            (war["a"],),
        )
        icbms = db.fetchone()[0]
    return {
        "air": air,
        "ground": ground,
        "naval": naval,
        "resolved": resolved,
        "icbms": icbms,
    }


def _client_for(client, war):
    with client.session_transaction() as sess:
        sess["user_id"] = war["a"]
    return client


def _fire(client, war):
    return _client_for(client, war).post(
        f"/war/{war['war']}/attack",
        data={
            "attack_type": "special",
            "special_unit": "icbms",
            "amount": "1",
            "targeted_unit": "soldiers",
        },
    )


@needs_db
def test_icbm_flag_off_costs_nothing(client, monkeypatch, icbm_war):
    monkeypatch.setattr(icbm_action_points, "enabled", lambda *a: False)
    _set_ap(icbm_war, 0)
    assert _fire(client, icbm_war).status_code == 302
    st = _war_state(icbm_war)
    assert (st["air"], st["ground"], st["naval"], st["icbms"]) == (0, 6, 6, 2)


@needs_db
def test_icbm_flag_on_charges_3_air_ap_until_empty(client, monkeypatch, icbm_war):
    monkeypatch.setattr(icbm_action_points, "enabled", lambda *a: True)
    _set_ap(icbm_war, 6)
    assert _fire(client, icbm_war).status_code == 302
    st = _war_state(icbm_war)
    assert (st["air"], st["ground"], st["naval"], st["icbms"]) == (3, 6, 6, 2)
    assert _fire(client, icbm_war).status_code == 302
    assert _war_state(icbm_war)["air"] == 0
    refused = _fire(client, icbm_war)
    assert refused.status_code == 400
    assert b"Not enough air action points" in refused.data
    assert _war_state(icbm_war)["icbms"] == 1


@needs_db
def test_icbm_flag_on_short_of_ap_uses_neither_missile_nor_slot(
    client, monkeypatch, icbm_war
):
    monkeypatch.setattr(icbm_action_points, "enabled", lambda *a: True)
    _set_ap(icbm_war, 2)
    assert _fire(client, icbm_war).status_code == 400
    st = _war_state(icbm_war)
    assert (st["air"], st["icbms"], st["resolved"]) == (2, 3, None)


@needs_db
def test_icbm_flag_on_missile_pause_costs_nothing(client, monkeypatch, icbm_war):
    from app_core import missile_pause

    monkeypatch.setattr(icbm_action_points, "enabled", lambda *a: True)
    monkeypatch.setattr(missile_pause, "paused", lambda user_id=None: True)
    _set_ap(icbm_war, 6)
    _fire(client, icbm_war)
    st = _war_state(icbm_war)
    assert (st["air"], st["icbms"], st["resolved"]) == (6, 3, None)


@needs_db
def test_icbm_flag_on_replayed_attack_costs_nothing(client, monkeypatch, icbm_war):
    """The saved session of a resolved strike is posted again via /wartarget."""
    monkeypatch.setattr(icbm_action_points, "enabled", lambda *a: True)
    _set_ap(icbm_war, 9)
    assert _fire(client, icbm_war).status_code == 302
    with client.session_transaction() as sess:
        assert sess.get("attack_units")  # the replayable state is still there
    resp = client.post("/wartarget", data={"targeted_unit": "soldiers"})
    assert resp.status_code == 400 and b"already resolved" in resp.data
    st = _war_state(icbm_war)
    assert (st["air"], st["icbms"]) == (6, 2)


@needs_db
def test_icbm_flag_on_strike_refused_by_the_fight_is_refunded(
    client, monkeypatch, icbm_war
):
    from attack_scripts.Nations import Military

    monkeypatch.setattr(icbm_action_points, "enabled", lambda *a: True)
    monkeypatch.setattr(
        Military, "special_fight", staticmethod(lambda *a: "Invalid target is selected!")
    )
    _set_ap(icbm_war, 6)
    _fire(client, icbm_war)
    st = _war_state(icbm_war)
    assert (st["air"], st["icbms"]) == (6, 3)


# ------------------------------------------------------------------ player-facing text
@needs_db
@pytest.mark.parametrize("on", [False, True])
def test_war_guide_text_follows_the_flags(client, monkeypatch, on):
    from app import app

    for name in (
        "iron_dome_per_projectile_on",
        "icbm_action_points_on",
        "war_reparations_slow_on",
    ):
        monkeypatch.setitem(app.jinja_env.globals, name, lambda *a: on)
    resp = client.get("/mechanics/war")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    for new_text, old_text in (
        (
            "Every warhead gets its own interception roll",
            "A single nuke is all-or-nothing",
        ),
        ("3 air AP, and the missiles are used up", "ICBMs / Nukes"),
        ("5% per day, the same as other war types", "Only 5% per day instead of 20%"),
    ):
        assert (new_text in html) is on
        assert (old_text in html) is not on
