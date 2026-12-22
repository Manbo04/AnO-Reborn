"""A stuck request thread must not turn a worker recycle into minutes of downtime.

Reproduces the production stall: ``--max-requests`` recycles the single worker, one request
thread never finishes, and without ``scripts/gunicorn.conf.py`` the old process hangs in
interpreter shutdown until the arbiter's timeout kills it.
"""

import os
import pathlib
import socket
import subprocess
import sys
import textwrap
import time
import urllib.request

import pytest

pytestmark = pytest.mark.no_server

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONF = ROOT / "scripts" / "gunicorn.conf.py"

APP = textwrap.dedent("""
    import os, time

    def app(environ, start_response):
        if environ["PATH_INFO"] == "/stuck":
            time.sleep(600)  # a request thread that never finishes
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [str(os.getpid()).encode()]
""")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(port, path, timeout=3):
    return urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout).read().decode()


def _wait_up(port, deadline):
    while time.time() < deadline:
        try:
            return int(_get(port, "/ping"))
        except Exception:
            time.sleep(0.2)
    return None


def test_worker_exit_hook_only_short_circuits_clean_exits(monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("ano_gunicorn_conf", CONF)
    conf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conf)
    exits = []
    monkeypatch.setattr(conf.os, "_exit", lambda code: exits.append(code))

    def run_hook(exc):
        try:
            raise exc
        except SystemExit:
            conf.worker_exit(None, None)

    run_hook(SystemExit(0))
    run_hook(SystemExit())
    assert exits == [0, 0]
    run_hook(SystemExit(3))  # WORKER_BOOT_ERROR must keep halting the arbiter
    run_hook(SystemExit(1))
    assert exits == [0, 0]
    conf.worker_exit(None, None)  # no exception in flight: nothing happens
    assert exits == [0, 0]


def test_recycle_is_fast_even_with_a_stuck_request_thread(tmp_path):
    (tmp_path / "stallapp.py").write_text(APP)
    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "gunicorn", "stallapp:app",
            "--bind", f"127.0.0.1:{port}", "--workers", "1", "--threads", "4",
            "--worker-class", "gthread", "--timeout", "40", "--graceful-timeout", "3",
            "--max-requests", "4", "--max-requests-jitter", "0",
            "--config", str(CONF),
        ],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(tmp_path)},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        first_pid = _wait_up(port, time.time() + 20)
        assert first_pid, "gunicorn did not start"
        stuck = subprocess.Popen(  # occupy one request thread forever
            [sys.executable, "-c", f"import urllib.request;urllib.request.urlopen('http://127.0.0.1:{port}/stuck', timeout=600)"]
        )
        time.sleep(0.5)
        for _ in range(6):  # push the worker past --max-requests
            try:
                _get(port, "/ping")
            except Exception:
                pass
        t0 = time.time()
        new_pid = None
        while time.time() - t0 < 15:
            pid = _wait_up(port, time.time() + 1)
            if pid and pid != first_pid:
                new_pid = pid
                break
            time.sleep(0.3)
        stuck.kill()
        assert new_pid, "no replacement worker within 15 s: the recycle hung on a stuck thread"
        assert time.time() - t0 < 15
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
