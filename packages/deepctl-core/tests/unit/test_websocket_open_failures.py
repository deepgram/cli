"""A WebSocket open that never got an answer.

DNS, a refused connection, TLS and a handshake that took too long map to
the coded errors REST calls give, through the connect helpers that
``dg listen``, ``dg speak`` (Flux) and ``dg debug probe`` share. Only
loopback is used; name resolution is made to fail rather than tried.
"""

from __future__ import annotations

import asyncio
import socket
import threading

import pytest
from deepctl_core import transport
from deepctl_core.transport import TransportError
from deepctl_core.websocket import connect_async, connect_sync

FAKE_KEY = "fa1ce0000000000000000000000000000000000d"
HEADERS = {"Authorization": f"Token {FAKE_KEY}"}


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Loopback:
    """A loopback host that answers each connection with ``reply`` (plain
    HTTP, so a TLS client fails), or holds it open when ``reply`` is None."""

    def __init__(self, reply: bytes | None) -> None:
        self.port = 0
        self._reply = reply
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if self._reply is None:
            await asyncio.sleep(30)
            writer.close()
            return
        # Read what the client sent (a TLS ClientHello) before answering,
        # and let the client hang up first: closing a socket with unread
        # data resets it on Windows, and the client would see an aborted
        # connection instead of a reply that isn't TLS.
        await reader.read(65536)
        writer.write(self._reply)
        await writer.drain()
        try:
            await asyncio.wait_for(reader.read(), 5)
        except (OSError, asyncio.TimeoutError):
            pass
        writer.close()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)

        async def start() -> None:
            server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
            self.port = server.sockets[0].getsockname()[1]
            self._ready.set()

        self._loop.run_until_complete(start())
        self._loop.run_forever()

    def __enter__(self) -> _Loopback:
        self._thread.start()
        assert self._ready.wait(5)
        return self

    def __exit__(self, *_exc: object) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)


def _open_async(url: str, **options: object) -> BaseException | None:
    async def go() -> None:
        async with connect_async(
            url, HEADERS, command="dg listen", payload="audio", **options
        ):
            pass

    try:
        asyncio.run(go())
    except BaseException as exc:  # inspected by the caller
        return exc
    return None


def _open_sync(url: str) -> BaseException | None:
    try:
        with connect_sync(url, HEADERS, command="dg speak", payload="text"):
            pass
    except BaseException as exc:  # inspected by the caller
        return exc
    return None


OPENERS = {"async": _open_async, "sync": _open_sync}


@pytest.mark.parametrize("mode", ["async", "sync"])
def test_refused_connection_is_network_unavailable(mode):
    err = OPENERS[mode](f"ws://127.0.0.1:{_closed_port()}/v1/listen")

    assert isinstance(err, TransportError)
    assert err.code == "network_unavailable"
    assert err.details == {"host": "127.0.0.1", "reason": transport.REASON_REFUSED}
    assert err.error == "Couldn't reach 127.0.0.1: connection refused."


@pytest.mark.parametrize("mode", ["async", "sync"])
def test_tls_failure_is_network_unavailable(mode):
    with _Loopback(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n") as srv:
        err = OPENERS[mode](f"wss://127.0.0.1:{srv.port}/v1/listen")

    assert isinstance(err, TransportError)
    assert err.code == "network_unavailable"
    assert err.details["reason"] == transport.REASON_TLS


@pytest.mark.parametrize("mode", ["async", "sync"])
def test_name_resolution_failure_is_network_unavailable(mode, monkeypatch):
    def no_such_host(*_args: object, **_kwargs: object) -> object:
        raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")

    monkeypatch.setattr(socket, "getaddrinfo", no_such_host)
    err = OPENERS[mode]("wss://api.example.invalid/v1/listen")

    assert isinstance(err, TransportError)
    assert err.code == "network_unavailable"
    assert err.details == {
        "host": "api.example.invalid",
        "reason": transport.REASON_DNS,
    }


def test_no_handshake_within_the_open_timeout_is_timeout():
    with _Loopback(None) as srv:
        err = _open_async(f"ws://127.0.0.1:{srv.port}/v1/listen", open_timeout=0.3)

    assert isinstance(err, TransportError)
    assert err.code == "timeout"
    assert err.details == {"host": "127.0.0.1", "timeout_s": 0.3}


def test_the_open_timeout_defaults_to_the_transport_one(monkeypatch):
    """websockets' own default is 10s too; the message names the timeout
    the open really had, so it is set explicitly."""
    import websockets.asyncio.client as client

    seen: dict[str, object] = {}

    class _Connect:  # stands in for websockets' connect: times out at once
        def __init__(self, *_args: object, **options: object) -> None:
            seen.update(options)

        def __await__(self):  # type: ignore[no-untyped-def]
            raise TimeoutError
            yield  # pragma: no cover

    monkeypatch.setattr(client, "connect", _Connect)
    err = _open_async("ws://127.0.0.1:1/v1/listen")

    assert seen["open_timeout"] == transport.WS_OPEN_TIMEOUT_S
    assert isinstance(err, TransportError)
    assert err.code == "timeout"
    assert err.details["timeout_s"] == transport.WS_OPEN_TIMEOUT_S


def test_an_error_that_is_not_a_failed_open_passes_through():
    from websockets.exceptions import InvalidURI

    err = _open_async("http://not-a-websocket-url/")

    assert isinstance(err, InvalidURI)
