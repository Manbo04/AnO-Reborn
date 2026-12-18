"""Guard rails on the (undeployed) MCP server, which has no Node step in CI.

``get_nation_info`` used to ``SELECT * FROM users`` (password hash, recovery key, TOTP secret,
verification token) into an LLM transcript, and ``query_database`` trusted a "starts with select"
prefix check. ``dist/`` is what ``npm start`` runs, so it must carry the same guards as ``src/``.
"""

import pathlib

import pytest

pytestmark = pytest.mark.no_server

MCP = pathlib.Path(__file__).resolve().parent.parent / "mcp-server"
FILES = [MCP / "src" / "index.ts", MCP / "dist" / "index.js"]


@pytest.mark.parametrize("path", FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_no_select_star_from_users(path):
    assert "SELECT * FROM users" not in path.read_text()


@pytest.mark.parametrize("path", FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_query_database_runs_in_a_read_only_transaction_with_timeouts(path):
    src = path.read_text()
    assert "BEGIN READ ONLY" in src
    assert "statement_timeout" in src
    assert "ROLLBACK" in src


def test_secret_columns_are_not_in_the_public_nation_column_list():
    src = (MCP / "src" / "index.ts").read_text()
    line = next(l for l in src.splitlines() if "id, username" in l)
    for secret in ("hash", "email", "recovery_key", "totp", "verification_token", "discord_id"):
        assert secret not in line, secret
