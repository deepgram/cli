"""The one-time notice that error reports are on.

Reporting is on by default, so dg says so before it sends anything. The
first run at a terminal prints FIRST_RUN_NOTICE to stderr, and reports start
with the run after it: the run that shows the notice sends nothing, and
neither does any run before it. An install that is never run by a person at
a terminal (a container, a script, an AI agent session) never reports.

"Shown" is an empty file, ``<cache>/telemetry/notice-shown``, in the cache
directory of the account's real home (``HOME`` and ``XDG_CACHE_HOME`` are
ignored, as for the help cache), so every session of one user reads the same
answer and a redirected home can't supply it. The directory and file follow
the cache's ownership rules (``deepctl._cache``). When the file can't be
read or written, the notice counts as not shown, and nothing is sent.
"""

from __future__ import annotations

import os
import sys

# Golden text, compared byte for byte with tests/golden/notice_first_run.txt.
# It names the same opt-outs as the `--help` footer (notice.NOTICE_ON).
FIRST_RUN_NOTICE = (
    "From the next run on, dg reports unexpected errors to Deepgram, with no "
    "flag values, paths or keys. Turn off: --no-telemetry, "
    "DEEPCTL_TELEMETRY_DISABLED=1, or telemetry.enabled: false in "
    "config.yaml. DO_NOT_TRACK=1 and CI turn it off too. This notice is "
    "shown once."
)

MARKER_DIR = "telemetry"
MARKER_FILE = "notice-shown"


def _marker(create: bool) -> str | None:
    """The marker's path, or None when its directory is missing or unsafe."""
    from deepctl import _cache

    directory = _cache._private_dir(MARKER_DIR, create=create, real=True)
    return None if directory is None else os.path.join(directory, MARKER_FILE)


def notice_shown() -> bool:
    """Whether an earlier run showed the notice to this user."""
    try:
        from deepctl import _cache

        path = _marker(create=False)
        return path is not None and _cache._read_private(path) is not None
    except Exception:
        return False


def _record_shown() -> bool:
    try:
        from deepctl import _cache

        path = _marker(create=True)
        if path is None:
            return False
        _cache._write_private(path, b"")
    except Exception:
        return False
    return True


def _person_at_terminal() -> bool:
    """stderr is a terminal, and this isn't an AI agent or automation."""
    try:
        if sys.stderr is None or not sys.stderr.isatty():
            return False
        from deepctl_core.output import is_agentic, is_ai_agent
    except Exception:
        return False
    return not (is_agentic() or is_ai_agent())


def claim_first_run_notice() -> str | None:
    """The notice to print on stderr now, or None.

    Call after ``init_telemetry``, and print what it returns. It returns the
    text only when the notice is all that keeps telemetry off for this run
    (so not for someone who opted out, or in a source checkout), a person is
    at the terminal, and the notice could be recorded as shown; it is
    recorded before it is returned, so it is printed at most once. This run
    still sends nothing.
    """
    from . import client

    if client._state["opt_out"] != "notice" or notice_shown():
        return None
    if not _person_at_terminal() or not _record_shown():
        return None
    return FIRST_RUN_NOTICE
