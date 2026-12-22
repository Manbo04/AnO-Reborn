"""Regression tests for coalition bugs from the 2026-12 code sweep (P3-F1, P3-F4)."""

import pathlib
import re

import pytest
from jinja2 import Environment

from app_core.coalitions import routes

pytestmark = pytest.mark.no_server

TEMPLATES = pathlib.Path(__file__).resolve().parent.parent / "templates"

OFFERS = [
    (11, 3, "Mutual Defence", "desc A", "Alpha Pact"),
    (12, 4, "Trade Accord", "desc B", "Beta Union"),
    (15, 9, "Non-aggression", "desc C", "Gamma League"),
]


def test_builder_makes_aligned_plain_lists():
    view = routes.build_ingoing_treaties(OFFERS)
    assert view["ids"] == [11, 12, 15]
    assert view["col_names"] == ["Alpha Pact", "Beta Union", "Gamma League"]
    for key in ("ids", "col_ids", "col_names", "treaty_names", "treaty_descriptions"):
        assert isinstance(view[key], list) and len(view[key]) == 3


def test_builder_handles_no_offers():
    view = routes.build_ingoing_treaties([])
    assert all(v == [] for v in view.values())


@pytest.mark.parametrize("name", ["coalition.html", "coalition_v2.html"])
def test_every_pending_offer_gets_a_row_with_accept_and_decline(name):
    """One row per offer used to render only the first (zip over a 1-tuple of lists)."""
    src = (TEMPLATES / name).read_text()
    start = src.index('{% for id, col_id, col_name, treaty_name, treaty_description in zip(ingoing_treaties')
    end = src.index("{% endfor %}", start) + len("{% endfor %}")
    env = Environment(autoescape=True)
    env.globals["zip"] = zip
    html = env.from_string(src[start:end]).render(
        ingoing_treaties=routes.build_ingoing_treaties(OFFERS)
    )
    assert re.findall(r"/accept_treaty/(\d+)", html) == ["11", "12", "15"]
    assert re.findall(r"/decline_treaty/(\d+)", html) == ["11", "12", "15"]
    for _, _, tname, desc, cname in OFFERS:
        assert tname in html and desc in html and cname in html


class _Cur:
    """Answers the scoped query and the fallback query from canned rows."""

    def __init__(self, scoped, fallback):
        self.scoped, self.fallback, self.sql, self._next = scoped, fallback, [], None

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        self._next = self.scoped if "JOIN" in sql else self.fallback

    def fetchone(self):
        return self._next


def test_join_request_resolves_to_the_actors_own_coalition(monkeypatch):
    monkeypatch.setattr(routes, "_members_tbl", lambda: "coalitions_legacy")
    cur = _Cur(scoped=(4,), fallback=(3,))  # applicant asked coalition 3 and 4; actor leads 4
    assert routes._request_coalition_id(cur, applicant_id=7, actor_id=20) == 4
    sql, params = cur.sql[0]
    assert "m.userid = %s" in sql and params == (20, 7)
    assert len(cur.sql) == 1


def test_join_request_falls_back_so_outsiders_still_get_the_permission_error(monkeypatch):
    monkeypatch.setattr(routes, "_members_tbl", lambda: "coalitions_legacy")
    assert routes._request_coalition_id(_Cur(None, (3,)), 7, 99) == 3
    assert routes._request_coalition_id(_Cur(None, None), 7, 99) is None
