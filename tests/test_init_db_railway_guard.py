"""init_db_railway.py drops every core table; it must refuse a database that has game data."""

import pytest

import init_db_railway

pytestmark = pytest.mark.no_server


class FakeCursor:
    def __init__(self, users_exists, has_rows):
        self.users_exists, self.has_rows, self.executed, self._row = users_exists, has_rows, [], None

    def execute(self, sql, params=None):
        self.executed.append(sql)
        if "to_regclass" in sql:
            self._row = ("users",) if self.users_exists else (None,)
        elif "EXISTS" in sql:
            self._row = (self.has_rows,)

    def fetchone(self):
        return self._row

    def close(self):
        pass


class FakeConn:
    def __init__(self, cursor):
        self.cur, self.closed = cursor, False

    def cursor(self):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def _run(monkeypatch, users_exists, has_rows, allow=None):
    cur = FakeCursor(users_exists, has_rows)
    conn = FakeConn(cur)
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/db")
    monkeypatch.delenv(init_db_railway.ALLOW_DESTRUCTIVE_ENV, raising=False)
    if allow:
        monkeypatch.setenv(init_db_railway.ALLOW_DESTRUCTIVE_ENV, allow)
    monkeypatch.setattr(init_db_railway.psycopg2, "connect", lambda url: conn)
    result = init_db_railway.create_database()
    return result, cur, conn


def _drops(cur):
    return [q for q in cur.executed if q.startswith("DROP TABLE")]


def test_refuses_a_database_with_users_and_drops_nothing(monkeypatch):
    result, cur, conn = _run(monkeypatch, users_exists=True, has_rows=True)
    assert result is False
    assert _drops(cur) == []
    assert conn.closed


def test_wrong_confirmation_value_still_refuses(monkeypatch):
    result, cur, _ = _run(monkeypatch, True, True, allow="1")
    assert result is False and _drops(cur) == []


def test_empty_database_is_initialised_without_any_flag(monkeypatch):
    _, cur, _ = _run(monkeypatch, users_exists=False, has_rows=False)
    assert _drops(cur), "a fresh database must still be set up"


def test_explicit_confirmation_allows_wiping_a_populated_database(monkeypatch):
    _, cur, _ = _run(monkeypatch, True, True, allow=init_db_railway.ALLOW_DESTRUCTIVE_VALUE)
    assert _drops(cur)
