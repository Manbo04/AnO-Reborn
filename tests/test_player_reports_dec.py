"""Player reports fixed 2026-12-11.

1. "Bad amount" when buying iron mines with auto-buy slots on.
2. Increased Funding: a lost spy could not be rebought.
3. Military page showed two different manpower numbers.
4. "Attack again" bounced to /wars.
5. Mass Purchase gets the "also buy the slots I need" checkbox.
6. Comfort is explained on the rations mechanics page.

DB tests need a THROWAWAY local Postgres in DATABASE_URL; every row they
create is removed in `finally`.
"""

import time

import pytest

import variables
from app_core.economy.building_costs import get_build_cost, land_city_purchase_cost
from app_core.military import services as military_services
from tests.test_province_ui_sweep import (  # noqa: F401 (client is a fixture)
    _cleanup,
    _create_user,
    _login,
    client,
    needs_local_db,
)


# ---------------------------------------------------------------------------
# 2. Spy capacity with Increased Funding
# ---------------------------------------------------------------------------


def _spy_room(monkeypatch, admin_buildings, owned, funded):
    monkeypatch.setattr(
        military_services,
        "get_building_counts",
        lambda db, cid: (0, 0, 0, admin_buildings, 0),
    )
    monkeypatch.setattr(
        military_services,
        "get_upgrades",
        lambda cid, db=None: {"increasedfunding": funded},
    )
    return military_services.compute_display_limits(1, None, {"spies": owned})["spies"]


@pytest.mark.parametrize(
    "admin,owned,funded,room",
    [
        (10, 139, True, 1),  # the report: at max, lost one, must be able to rebuy
        (10, 140, True, 0),
        (10, 100, True, 40),
        (10, 0, True, 140),
        (7, 0, True, 98),
        (10, 150, True, 0),
        (10, 99, False, 1),
        (10, 100, False, 0),
        (10, 120, False, 0),
    ],
)
def test_spy_room_is_boosted_capacity_minus_owned(monkeypatch, admin, owned, funded, room):
    assert _spy_room(monkeypatch, admin, owned, funded) == room


# ---------------------------------------------------------------------------
# 6. Comfort explanation matches the code
# ---------------------------------------------------------------------------


def test_comfort_is_explained_with_the_numbers_from_the_code():
    import os

    from app_core.game_ticks.population import nation_comfort, overcrowding_efficiency

    path = os.path.join(
        os.path.dirname(__file__), "..", "templates", "mechanics", "rations.html"
    )
    with open(path, encoding="utf-8") as fh:
        html = fh.read()
    section = html.split('id="comfort"', 1)[1].split("<!-- FAQ -->", 1)[0]

    assert "How Does Comfort Work?" in section
    assert f"{variables.NATION_COMFORT_BASE:,}" in section
    assert f"{variables.CITY_POP_CAP:,}" in section
    assert f"{variables.LAND_POP_CAP:,}" in section
    assert round(nation_comfort(1, 0) - nation_comfort(0, 0), -4) == 750_000
    assert round(nation_comfort(0, 1) - nation_comfort(0, 0), -4) == 120_000
    assert "750,000" in section and "120,000" in section
    assert variables.DEFAULT_HAPPINESS_GROWTH_MULTIPLIER == 0.04
    assert variables.DEFAULT_POLLUTION_GROWTH_MULTIPLIER == 0.02
    for text in ("0.08% per point", "+4%", "0.04% per point", "-2%"):
        assert text in section
    assert round(overcrowding_efficiency(2, 1) * 100) == 71 and "71%" in section
    assert overcrowding_efficiency(4, 1) == 0.5 and "50%" in section
    assert variables.RATIONS_DISTRIBUTION_PER_BUILDING["malls"] == 5_000_000
    assert round(nation_comfort(20, 100), -5) == 31_500_000 and "31,500,000" in section


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


def _db(fn):
    from database import get_db_connection

    with get_db_connection() as conn:
        db = conn.cursor()
        out = fn(db)
        conn.commit()
    return out


def _set_stock(db, uid, resource, qty):
    db.execute("SELECT resource_id FROM resource_dictionary WHERE name=%s", (resource,))
    rid = db.fetchone()[0]
    db.execute(
        "INSERT INTO user_economy (user_id, resource_id, quantity) VALUES (%s,%s,%s) "
        "ON CONFLICT (user_id, resource_id) DO UPDATE SET quantity = EXCLUDED.quantity",
        (uid, rid, qty),
    )


def _purge(uid):
    def run(db):
        db.execute("DELETE FROM wars WHERE attacker=%s OR defender=%s", (uid, uid))
        db.execute("DELETE FROM news WHERE destination_id=%s", (uid,))
        db.execute("DELETE FROM user_military WHERE user_id=%s", (uid,))
        db.execute("DELETE FROM user_economy WHERE user_id=%s", (uid,))

    _db(run)
    _cleanup(uid)


# ---------------------------------------------------------------------------
# 1. Slot quote for a large order
# ---------------------------------------------------------------------------


@needs_local_db
def test_slot_quote_for_a_huge_order_is_priced_not_bad_amount(client):
    uid, pids = _db(lambda db: _create_user(db, 1_000, [(1, 5, 1000)]))
    try:
        _login(client, uid)
        r = client.get(f"/api/province/{pids[0]}/slot_cost?slot=land&n=150000")
        assert r.status_code == 200, r.get_data(as_text=True)
        assert r.get_json()["gold"] == land_city_purchase_cost("land", 5, 150000, [])
        assert r.get_json()["have"] == 1_000
        for bad in ("0", "-3", "abc", "99999999999"):
            r = client.get(f"/api/province/{pids[0]}/slot_cost?slot=land&n={bad}")
            assert r.status_code == 400
            assert "Nothing was bought" in r.get_json()["error"]
    finally:
        _purge(uid)


# ---------------------------------------------------------------------------
# 3. One manpower number on the military page
# ---------------------------------------------------------------------------


@needs_local_db
@pytest.mark.parametrize("pool,pool_is_tighter", [(777_777, False), (1_234, True)])
def test_military_badge_and_text_show_the_same_free_manpower(
    client, monkeypatch, pool, pool_is_tighter
):
    monkeypatch.setenv("THEME_V2_PAGES", "military")
    def make(db):
        uid, pids = _create_user(db, 0, [(1, 1, 1_000_000)])
        db.execute(
            "UPDATE provinces SET pop_children=0, pop_working=600000, pop_elderly=400000 "
            "WHERE id=%s",
            (pids[0],),
        )
        db.execute("UPDATE stats SET manpower=%s WHERE id=%s", (pool, uid))
        db.execute("SELECT pop_working FROM provinces WHERE id=%s", (pids[0],))
        return uid, db.fetchone()[0]

    uid, working = _db(make)
    try:
        from app import app
        from app_core.military.manpower import calc_manpower_cap

        _login(client, uid)
        r = client.get("/military")
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        free = app.jinja_env.filters["fmt"](calc_manpower_cap(working))
        assert f"Free manpower {free}" in html  # the badge
        assert f"used, {free} free" in html  # the paragraph
        assert ("recruits are ready right now" in html) is pool_is_tighter
    finally:
        _purge(uid)


# ---------------------------------------------------------------------------
# 4. "Attack again" from the battle report
# ---------------------------------------------------------------------------


@needs_local_db
def test_attack_again_from_result_page_launches_the_same_attack(client):
    def make(db):
        a, _ = _create_user(db, 0, [(1, 1, 1_000_000)])
        d, _ = _create_user(db, 0, [(1, 1, 1_000_000)])
        now = time.time()
        db.execute(
            "INSERT INTO wars (attacker, defender, war_type, agressor_message, "
            "start_date, last_visited) VALUES (%s,%s,'Sustained','t',%s,%s) RETURNING id",
            (a, d, now, now),
        )
        war_id = db.fetchone()[0]
        db.execute("SELECT unit_id FROM unit_dictionary WHERE name='soldiers'")
        soldiers = db.fetchone()[0]
        db.execute(
            "INSERT INTO user_military (user_id, unit_id, quantity) VALUES (%s,%s,5000)",
            (a, soldiers),
        )
        for res in ("ammunition", "gasoline", "rations"):
            _set_stock(db, a, res, 1_000_000)
        return a, d, war_id

    a, d, war_id = _db(make)
    try:
        _login(client, a)
        r = client.post(
            f"/war/{war_id}/attack", data={"attack_type": "ground", "soldiers": "100"}
        )
        assert r.status_code == 302 and r.location.endswith("/warResult"), r.get_data(
            as_text=True
        )
        r = client.get("/warResult")
        assert r.status_code == 200
        assert f"/war/{war_id}/repeat_attack" in r.get_data(as_text=True)
        # warResult cleared the enemy from the session: this used to send the
        # button to /wars.
        with client.session_transaction() as sess:
            assert "enemy_id" not in sess

        r = client.post(f"/war/{war_id}/repeat_attack")
        assert r.status_code == 302 and r.location.endswith("/warResult"), r.location
        with client.session_transaction() as sess:
            prepared = dict(sess)
        assert prepared["war_domain"] == "ground"
        assert prepared["enemy_id"] == d
        r = client.get("/warResult")
        assert r.status_code == 200
        assert "Battle Report" in r.get_data(as_text=True)

        # Replay protection is untouched: the same prepared attack can't run twice.
        with client.session_transaction() as sess:
            sess.update(prepared)
        r = client.get("/warResult")
        assert r.status_code == 400
        assert "already resolved" in r.get_data(as_text=True)
    finally:
        _purge(a)
        _purge(d)


# ---------------------------------------------------------------------------
# 5. Mass Purchase: also buy the slots I need
# ---------------------------------------------------------------------------


def _farm_state(uid, pids):
    def run(db):
        db.execute("SELECT gold FROM stats WHERE id=%s", (uid,))
        gold = db.fetchone()[0]
        out = []
        for pid in pids:
            db.execute("SELECT land FROM provinces WHERE id=%s", (pid,))
            land = db.fetchone()[0]
            db.execute(
                "SELECT COALESCE(SUM(ub.quantity),0) FROM user_buildings ub "
                "JOIN building_dictionary bd ON bd.building_id=ub.building_id "
                "WHERE ub.province_id=%s AND bd.name='farms'",
                (pid,),
            )
            out.append((land, int(db.fetchone()[0])))
        return gold, out

    return _db(run)


def _mass_setup(gold, stock_multiplier):
    def make(db):
        uid, pids = _create_user(db, gold, [(1, 1, 1000), (1, 10, 1000)])
        for res, amt in get_build_cost("farms", [])["resources"].items():
            _set_stock(db, uid, res, int(amt) * stock_multiplier)
        return uid, pids

    return _db(make)


def _mass_form(pids, auto):
    data = {"building": "farms", "purchase_type": "add", "quantity": "4",
            "province_ids": [str(p) for p in pids]}
    if auto:
        data["auto_slots"] = "1"
    return data


@needs_local_db
def test_mass_purchase_auto_slots_buys_only_the_missing_slots(client):
    start = 1_000_000_000
    uid, pids = _mass_setup(start, 100)
    farm = get_build_cost("farms", [])["gold"]
    slots = land_city_purchase_cost("land", 1, 3, [])  # P0: 1 free of 4 wanted
    try:
        _login(client, uid)
        body = {"building": "farms", "purchase_type": "add", "quantity": 4,
                "province_ids": pids}
        plain = client.post("/mass_purchase/preview", json=body).get_json()
        assert plain["total_cost"] == farm * 8 and plain["extra_slots"] == 0
        quoted = client.post(
            "/mass_purchase/preview", json=dict(body, auto_slots=True)
        ).get_json()
        assert quoted["extra_slots"] == 3 and quoted["slot_type"] == "land"
        assert quoted["slot_cost"] == slots
        assert quoted["total_cost"] == farm * 8 + slots

        # Off by default: the province without room is skipped, no slots bought.
        client.post("/mass_purchase/buy", data=_mass_form(pids, auto=False))
        gold, rows = _farm_state(uid, pids)
        assert rows == [(1, 0), (10, 4)]
        assert gold == start - farm * 4

        # Ticked: P0 buys 3 land, P1 (6 free) buys none.
        client.post("/mass_purchase/buy", data=_mass_form(pids, auto=True))
        gold2, rows = _farm_state(uid, pids)
        assert rows == [(4, 4), (10, 8)]
        assert gold2 == gold - farm * 8 - slots
    finally:
        _purge(uid)


@needs_local_db
@pytest.mark.parametrize("short_of", ["gold", "materials"])
def test_mass_purchase_auto_slots_buys_nothing_when_short(client, short_of):
    farm = get_build_cost("farms", [])["gold"]
    slots = land_city_purchase_cost("land", 1, 3, [])
    if short_of == "gold":
        # Enough for the slots alone, not slots + 4 farms.
        start, stock = slots + farm * 4 - 1, 100
    else:
        assert get_build_cost("farms", [])["resources"], "farms need materials"
        start, stock = 1_000_000_000, 1
    uid, pids = _mass_setup(start, stock)
    try:
        _login(client, uid)
        client.post("/mass_purchase/buy", data=_mass_form(pids[:1], auto=True))
        gold, rows = _farm_state(uid, pids[:1])
        assert rows == [(1, 0)]
        assert gold == start
    finally:
        _purge(uid)


@needs_local_db
def test_mass_purchase_page_has_the_checkbox_unticked(client, monkeypatch):
    monkeypatch.setenv("THEME_V2_PAGES", "mass_purchase")
    uid, _ = _db(lambda db: _create_user(db, 0, [(1, 1, 1000)]))
    try:
        _login(client, uid)
        html = client.get("/mass_purchase").get_data(as_text=True)
        assert "Also buy the land/city slots I need" in html
        tag = html.split('id="massPurchaseAutoSlots"', 1)[1].split("/>", 1)[0]
        assert "checked" not in tag
    finally:
        _purge(uid)
