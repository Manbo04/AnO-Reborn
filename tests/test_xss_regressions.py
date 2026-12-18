"""Regression tests for the XSS fixes from the 2026-12 code sweep.

Covers:
- P4-F1: the Discord OAuth callback must never echo ``?error=`` back as HTML.
- P7-F1: user-controlled names must not be interpolated into JS string
  literals inside inline handlers (autoescape does not protect those, because
  the browser decodes ``&#39;`` back to ``'`` before the JS parses).
- P7-F2: map JS must escape names before putting them in ``innerHTML``.
"""

import pathlib
import re

import pytest

from app import app as flask_app

pytestmark = pytest.mark.no_server


@pytest.fixture
def client():
    flask_app.config["TESTING"] = True
    return flask_app.test_client()


ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "templates"

# `confirm('...{{ x }}...')` -- a template expression inside a JS string literal.
_JS_STRING_INTERPOLATION = re.compile(
    r"""on(?:click|submit|change)="[^"]*confirm\(\s*'[^'"]*\{\{""", re.IGNORECASE
)


def test_no_template_interpolates_into_inline_handler_js_strings():
    offenders = []
    for path in sorted(TEMPLATES.rglob("*.html")):
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if _JS_STRING_INTERPOLATION.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{lineno}")
    assert not offenders, (
        "User data inside a quoted JS string in an inline handler is XSS "
        "(autoescape is undone by the HTML parser). Use "
        "`{{ (msg)|tojson|forceescape }}` instead: " + ", ".join(offenders)
    )


def test_tojson_forceescape_pattern_neutralises_break_out():
    # Use Flask's real tojson filter so the test tracks production behaviour.
    from flask import Flask

    app = Flask(__name__)
    tpl = app.jinja_env.from_string(
        "<b onclick=\"return confirm({{ ('Leave ' ~ (n) ~ '?')|tojson|forceescape }})\">"
    )
    hostile = "x');alert(document.domain);//"
    with app.app_context():
        out = tpl.render(n=hostile)
    # The raw break-out sequence must not survive in any decodable form.
    assert "');alert" not in out
    assert "&#39;);alert" not in out
    assert "\\u0027);alert" in out


@pytest.mark.parametrize("value", ["<script>alert(1)</script>", '"><img src=x onerror=alert(1)>'])
def test_discord_callback_does_not_reflect_error_param(client, value):
    resp = client.get("/callback", query_string={"error": value})
    body = resp.get_data(as_text=True)
    assert value not in body
    assert "<script>alert(1)</script>" not in body
    assert resp.status_code in (301, 302, 303, 307, 308)
    assert resp.headers["Location"].endswith("/login")


def test_game_map_escapes_user_names_in_innerhtml():
    src = (TEMPLATES / "game_map.html").read_text()
    for raw in ("${p.name}", "${e.attacker}", "${e.province}"):
        assert raw not in src, f"{raw} is rendered unescaped in game_map.html"
    assert "escHtml(p.name)" in src
    assert "escHtml(e.attacker)" in src and "escHtml(e.province)" in src
