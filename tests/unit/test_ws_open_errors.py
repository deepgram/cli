"""A live WebSocket open that fails: what a person and a script see.

A Flux model name the API doesn't serve is refused at the handshake with
a 400; a host that can't be reached never answers at all. Either way dg
reports it once, with the reason and no "bug in dg" hint; under ``-o
json`` the error document is on stdout; the exit code is 1. Each case
runs dg in a fresh interpreter against loopback (a server that refuses
the upgrade, or a closed port), so nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
import threading
from typing import TYPE_CHECKING

import pytest

from .test_stream_discipline import ENTRY, FAKE_KEY, _env

if TYPE_CHECKING:
    from pathlib import Path

REASON = "No such model: flux-general-en-v1.5x"
BODY = json.dumps(
    {
        "err_code": "Bad Request",
        "err_msg": f"{REASON} (key {FAKE_KEY})",
        "request_id": "00000000-0000-0000-0000-000000000000",
    }
).encode()
ERROR = f"Deepgram rejected the request (HTTP 400): {REASON} (key ****)"


class _Refusing:
    """A loopback host that answers every request with a 400 and ``BODY``."""

    def __init__(self) -> None:
        self.port = 0
        self.requests: list[bytes] = []
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            self.requests.append(
                await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            )
        except (asyncio.IncompleteReadError, asyncio.TimeoutError):
            self.requests.append(b"")
        writer.write(
            b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\n"
            # Deepgram's error responses repeat Vary.
            + b"Vary: origin\r\nVary: access-control-request-method\r\n"
            + f"Content-Length: {len(BODY)}\r\n".encode()
            + b"Connection: close\r\n\r\n"
            + BODY
        )
        await writer.drain()
        writer.close()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)

        async def start() -> None:
            server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
            self.port = server.sockets[0].getsockname()[1]
            self._ready.set()

        self._loop.run_until_complete(start())
        self._loop.run_forever()

    def __enter__(self) -> _Refusing:
        self._thread.start()
        assert self._ready.wait(5)
        return self

    def __exit__(self, *_exc: object) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    root = tmp_path / "home"
    root.mkdir()
    return root


@pytest.fixture
def server():
    with _Refusing() as srv:
        yield srv


LISTEN = (
    "listen",
    "-",
    "-m",
    "flux-general-en-v1.5x",
    "--encoding",
    "linear16",
    "--sample-rate",
    "16000",
)
SPEAK = ("speak", "hello", "-m", "flux-alexis-en", "-f", "out.raw")


def _dg(home: Path, port: int, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-c", ENTRY, *args],
        input=b"\0" * 3200 if "listen" in args else b"",
        capture_output=True,
        env=_env(home, DEEPGRAM_BASE_URL=f"http://127.0.0.1:{port}"),
        timeout=60,
        cwd=home,
    )


def _text(proc: subprocess.CompletedProcess[bytes]) -> tuple[str, str]:
    return proc.stdout.decode(), proc.stderr.decode()


def _error_lines(stderr: str) -> list[str]:
    return [
        line
        for line in stderr.splitlines()
        if "rejected the request" in line
        or "Couldn't reach" in line
        or "Command failed" in line
    ]


@pytest.mark.timeout(90)
@pytest.mark.parametrize("command", [LISTEN, SPEAK], ids=["listen", "speak"])
def test_json_puts_one_error_document_on_stdout(home, server, command):
    proc = _dg(home, server.port, "-o", "json", *command)
    stdout, stderr = _text(proc)

    assert proc.returncode == 1, stderr
    assert len(server.requests) == 1
    assert f"Token {FAKE_KEY}".encode() in server.requests[0]
    doc = json.loads(stdout)  # one document, nothing around it
    assert doc["status"] == "error"
    assert doc["code"] == "invalid_argument"
    assert doc["error"] == ERROR
    assert doc["details"] == {"http_status": 400}
    assert "bug in dg" not in doc["hint"]
    # stderr says it once, with the reason, and doesn't blame dg.
    assert _error_lines(stderr) == [f"ERROR: {ERROR}"]
    assert "bug in dg" not in stderr
    assert FAKE_KEY not in stdout + stderr


@pytest.mark.timeout(90)
@pytest.mark.parametrize("command", [LISTEN, SPEAK], ids=["listen", "speak"])
def test_text_mode_reports_once_with_the_reason(home, server, command):
    proc = _dg(home, server.port, *command)
    stdout, stderr = _text(proc)

    assert proc.returncode == 1, stderr
    errors = _error_lines(stderr)
    assert len(errors) == 1, stderr
    assert ERROR in errors[0]
    assert "bug in dg" not in stderr
    assert "Command failed" not in stdout + stderr
    assert FAKE_KEY not in stdout + stderr


# ── A host that never answers ───────────────────────────────────────────

REFUSED = "Couldn't reach 127.0.0.1: connection refused."


@pytest.fixture
def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.timeout(90)
@pytest.mark.parametrize("command", [LISTEN, SPEAK], ids=["listen", "speak"])
def test_unreachable_host_json_is_network_unavailable(home, closed_port, command):
    proc = _dg(home, closed_port, "-o", "json", *command)
    stdout, stderr = _text(proc)

    assert proc.returncode == 1, stderr
    doc = json.loads(stdout)  # one document, nothing around it
    assert doc["status"] == "error"
    assert doc["code"] == "network_unavailable"
    assert doc["error"] == REFUSED
    assert doc["details"] == {"host": "127.0.0.1", "reason": "connection refused"}
    assert _error_lines(stderr) == [f"ERROR: {REFUSED}"]
    assert "bug in dg" not in stdout + stderr


@pytest.mark.timeout(90)
@pytest.mark.parametrize("command", [LISTEN, SPEAK], ids=["listen", "speak"])
def test_unreachable_host_text_mode_reports_once(home, closed_port, command):
    proc = _dg(home, closed_port, *command)
    stdout, stderr = _text(proc)

    assert proc.returncode == 1, stderr
    errors = _error_lines(stderr)
    assert len(errors) == 1, stderr
    assert REFUSED in errors[0]
    assert "bug in dg" not in stdout + stderr
    assert "Command failed" not in stdout + stderr
