"""Editor/OS/tool junk must not be committed (a 58 MB node_modules and .DS_Store files were)."""

import pathlib
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.no_server

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _tracked():
    if not shutil.which("git") or not (ROOT / ".git").exists():
        pytest.skip("needs a git checkout")
    proc = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True
    )
    if proc.returncode != 0:
        pytest.skip("git cannot read this checkout: " + proc.stderr.strip()[:80])
    return proc.stdout.splitlines()


def test_no_node_modules_tracked():
    bad = [f for f in _tracked() if "node_modules/" in f]
    assert not bad, f"{len(bad)} files under node_modules are tracked, e.g. {bad[:3]}"


def test_no_os_or_tool_junk_tracked():
    junk = (".DS_Store", ".coverage")
    bad = [f for f in _tracked() if f.rsplit("/", 1)[-1] in junk]
    assert not bad, bad


def test_gitignore_covers_them():
    text = (ROOT / ".gitignore").read_text().splitlines()
    for rule in (".DS_Store", ".coverage", "node_modules/"):
        assert rule in text, f".gitignore is missing {rule}"
