"""The news ticker polls /api/global_events once a minute per tab (60/hour).

The default limit is 50/hour per IP, so every long-lived tab got HTTP 429s
(~900 a day in production). The route has its own, higher cap instead.
"""

import pytest

from app import app as flask_app
from extensions import limiter

pytestmark = pytest.mark.no_server


@pytest.fixture
def client():
    flask_app.config["TESTING"] = True
    limiter.reset()
    yield flask_app.test_client()
    limiter.reset()


def _status(client):
    return client.get(
        "/api/global_events", environ_overrides={"REMOTE_ADDR": "203.0.113.7"}
    ).status_code


def test_one_tab_polling_for_an_hour_is_never_rate_limited(client):
    statuses = [_status(client) for _ in range(65)]  # a bit over one hour of 60s polls
    assert 429 not in statuses


def test_the_route_still_has_a_cap(client):
    statuses = [_status(client) for _ in range(305)]
    assert statuses.count(429) >= 1
