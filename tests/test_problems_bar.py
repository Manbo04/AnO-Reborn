import os

import pytest

from app_core import problems_bar as pb

pytestmark = pytest.mark.no_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _health(*provinces):
    return {"rows": [{"id": i, "name": n, "powered": p} for i, n, p in provinces]}


def test_healthy_nation_has_no_items():
    assert pb.build_problems(7, _health((1, "Alpha", True)), 500, 100,
                             {"iron": 5, "money": -900}, {"iron": 0}) == []


def test_single_dark_province_links_to_it():
    items = pb.build_problems(7, _health((1, "Alpha", False), (2, "Beta", True)),
                              500, 100, {}, {})
    assert items == [{"key": "power", "icon": "power_off",
                      "text": "No power: Alpha", "href": "/province/1"}]


def test_many_dark_provinces_are_summarised():
    health = _health(*[(i, f"P{i}", False) for i in range(1, 6)])
    item = pb.build_problems(7, health, 500, 100, {}, {})[0]
    assert item["text"] == "No power: P1, P2, P3 +2 more"
    assert item["href"] == "/country/id=7"


def test_rations_short():
    items = pb.build_problems(7, None, 40, 1000, {"rations": -1000}, {"rations": 40})
    assert [i["key"] for i in items] == ["rations"]
    assert items[0]["text"] == "Rations: 40 left, 1,000 needed per hour"


def test_only_resources_running_out_within_a_day_most_urgent_first():
    net = {"iron": -10, "coal": -10, "consumer_goods": -10, "lead": -1,
           "money": -10, "energy": -10, "copper": 3}
    stocks = {"iron": 100, "coal": 0, "consumer_goods": 235, "lead": 24}
    items = pb.build_problems(7, None, 0, 0, net, stocks)
    # lead lasts exactly 24h, so it is not listed yet
    assert [i["text"] for i in items] == [
        "Coal ran out", "Iron runs out in 10h", "Consumer goods runs out in 23h",
    ]


def test_load_failure_hides_the_bar(monkeypatch):
    def boom(user_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(pb, "_load", boom)
    assert pb.nation_problems(987654321) == []


def test_flag_ships_off_and_template_does_not_inject_html():
    with open(os.path.join(ROOT, "migrations", "20261211_1500_problems_bar_flag.sql")) as f:
        assert "VALUES ('problems_bar', FALSE" in f.read()
    with open(os.path.join(ROOT, "templates", "partials", "problems_bar.html")) as f:
        assert "innerHTML" not in f.read()
