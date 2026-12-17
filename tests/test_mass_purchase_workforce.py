"""Mass Purchase preview warns when an order leaves jobs unfilled (Dec 2026 report:
negative workers but the summary said everything was fine)."""
import variables
from province import _mass_workforce_quote


def test_short_on_workers_is_reported():
    jobs = variables.BUILDING_EMPLOYMENT_MATRICES["component_factories"]["worker_count"]
    q = _mass_workforce_quote(
        "component_factories", 10, wf={"jobs_needed": 2_610_000, "jobs_available": 0}
    )
    assert q["unfilled"] == 2_610_000 + jobs * 10
    assert q["new_jobs"] == jobs * 10
    assert q["efficiency"] == variables.PRODUCTION_EFFICIENCY_MIN


def test_enough_workers_is_ok():
    q = _mass_workforce_quote(
        "component_factories", 1, wf={"jobs_needed": 0, "jobs_available": 10**9}
    )
    assert q["unfilled"] == 0 and q["efficiency"] == 1.0


def test_no_jobs_building_has_no_quote():
    assert _mass_workforce_quote("cityCount", 5, wf={}) is None
    assert _mass_workforce_quote("component_factories", 0, wf={}) is None
