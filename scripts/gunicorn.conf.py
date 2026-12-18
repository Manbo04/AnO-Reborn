"""Gunicorn hooks for the production web service (see scripts/start_production.sh).

Why this exists: with ``--max-requests`` the single gthread worker is recycled every few
hours. After the arbiter logs "Worker exiting", Python's interpreter shutdown joins every
thread of gunicorn's request thread pool (``concurrent.futures`` ``_python_exit``). If any
request thread is still blocked (a long-lived connection that never finishes), that join
never returns, the arbiter cannot reap the old process, and with one worker the site is
down until the arbiter's timeout kills it. Production logs showed ~105 s of downtime per
recycle, several times a day.

By this point the worker has already stopped accepting connections and finished its
graceful shutdown, so leaving immediately loses nothing a SIGABRT at the timeout would not.
"""

import logging
import os
import sys


def worker_exit(server, worker):
    """Leave right after a *clean* exit instead of joining straggler request threads.

    Only a clean exit (``SystemExit(0)``/``None``) is short-circuited. Boot failures exit
    with gunicorn's WORKER_BOOT_ERROR code and must keep halting the arbiter, so anything
    else falls through to the normal shutdown.
    """
    exc = sys.exc_info()[1]
    if not isinstance(exc, SystemExit) or exc.code not in (0, None):
        return
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(0)
