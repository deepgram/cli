"""A WebSocket upgrade the server refuses with an HTTP status.

A Flux model name the API doesn't serve (a typo in a pinned suffix, or a
pinned name tried before it is live) is refused with a 400 at the
handshake. The connect helpers turn that into the coded error the REST
path gives, with the server's reason, made safe to print. A raw TCP
server on loopback answers the upgrade, so the real websockets client is
exercised on whatever version is installed.
"""

from __future__ import annotations

import asyncio
import json
import threading
from unittest.mock import Mock

import pytest
from deepctl_core import Config, DeepgramClient, transport
from deepctl_core.auth import AuthManager
from deepctl_core.transport import TransportError
from deepctl_core.websocket import RedirectRefused, connect_async, connect_sync

FAKE_KEY = "fa1ce0000000000000000000000000000000000d"
HEADERS = {"Authorization": f"Token {FAKE_KEY}"}
REASON = "No such model: flux-general-en-v1.5x"


def _deepgram_body(message: str) -> bytes:
    return json.dumps(
        {
            "err_code": "Bad Request",
            "err_msg": message,
            "request_id": "00000000-0000-0000-0000-000000000000",
        }
    ).encode()


class _Refusing:
    """One loopback host that answers every upgrade with ``status``,
    ``headers`` (raw header lines) and ``body``, on its own loop."""

    def __init__(
        self,
        status: str = "400 Bad Request",
        body: bytes = b"",
        headers: bytes = b"",
    ) -> None:
        self.port = 0
        self.requests: list[bytes] = []
        self._status = status
        self._body = body
        self._headers = headers
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/v2/listen?model=flux-general-en-v1.5x"

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            self.requests.append(
                await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            )
        except (asyncio.IncompleteReadError, asyncio.TimeoutError):
            self.requests.append(b"")
        writer.write(
            f"HTTP/1.1 {self._status}\r\n".encode()
            + b"Content-Type: application/json\r\n"
            + self._headers
            + f"Content-Length: {len(self._body)}\r\n".encode()
            + b"Connection: close\r\n\r\n"
            + self._body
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


def _open_async(url: str) -> BaseException | None:
    async def go() -> None:
        async with connect_async(url, HEADERS, command="dg listen", payload="audio"):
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
def test_400_maps_to_invalid_argument_with_the_server_reason(mode):
    with _Refusing(body=_deepgram_body(REASON)) as server:
        err = OPENERS[mode](server.url)

    assert len(server.requests) == 1
    assert isinstance(err, TransportError)
    assert not isinstance(err, RedirectRefused)
    assert err.code == "invalid_argument"
    assert err.details == {"http_status": 400}
    assert err.error == f"Deepgram rejected the request (HTTP 400): {REASON}"


@pytest.mark.parametrize("mode", ["async", "sync"])
def test_the_key_is_scrubbed_from_the_reason(mode):
    body = _deepgram_body(f"Key {FAKE_KEY} can't use flux-general-en-v1.5x")
    with _Refusing(body=body) as server:
        err = OPENERS[mode](server.url)

    assert isinstance(err, TransportError)
    assert FAKE_KEY not in err.error
    assert FAKE_KEY[-8:] not in err.error
    assert "Key **** can't use flux-general-en-v1.5x" in err.error


def test_a_plain_text_body_is_the_reason():
    with _Refusing(body=b"model not found\n") as server:
        err = _open_async(server.url)

    assert isinstance(err, TransportError)
    assert err.error == "Deepgram rejected the request (HTTP 400): model not found"


def test_an_empty_body_falls_back_to_the_status_phrase():
    with _Refusing() as server:
        err = _open_async(server.url)

    assert isinstance(err, TransportError)
    assert err.error == "Deepgram rejected the request (HTTP 400): Bad Request"


def test_control_characters_and_length_are_bounded():
    hostile = "\x1b[31mred\x1b[0m \x07bell\x9b " + "x" * 5000
    with _Refusing(body=_deepgram_body(hostile)) as server:
        err = _open_async(server.url)

    assert isinstance(err, TransportError)
    reason = err.values["api_message"]
    assert all(c.isprintable() for c in reason)
    assert "\x1b" not in err.error
    assert "\x07" not in err.error
    assert len(reason) <= 200
    assert reason.startswith("[31mred[0m bell")


def test_invalid_utf8_in_the_body_is_replaced():
    with _Refusing(body=b"bad \xff\xfe model") as server:
        err = _open_async(server.url)

    assert isinstance(err, TransportError)
    assert err.values["api_message"] == "bad �� model"


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("401 Unauthorized", "auth_invalid"),
        ("403 Forbidden", "auth_forbidden"),
        ("429 Too Many Requests", "rate_limited"),
        ("503 Service Unavailable", "server_error"),
    ],
)
def test_other_refusals_map_by_status(status, code):
    with _Refusing(status=status, body=_deepgram_body("nope")) as server:
        err = _open_async(server.url)

    assert isinstance(err, TransportError)
    assert err.code == code


def test_404_names_the_path_not_the_query():
    with _Refusing(status="404 Not Found") as server:
        err = _open_async(server.url)

    assert isinstance(err, TransportError)
    assert err.code == "not_found"
    assert err.details["path"] == "/v2/listen"


def test_bytearray_body_from_invalid_status_is_read():
    """websockets 14 and later hand the body over as a bytearray; the
    REST-table mapping reads it like bytes."""
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    response = Response(
        400, "Bad Request", Headers(), bytearray(_deepgram_body(REASON))
    )
    mapped = transport.map_exception(InvalidStatus(response))
    assert mapped is not None
    assert mapped.code == "invalid_argument"
    assert mapped.values["api_message"] == REASON


def test_flux_speak_reports_the_server_reason():
    """dg speak's Flux stream goes through the same mapping."""
    with _Refusing(body=_deepgram_body(REASON)) as server:
        auth = Mock(spec=AuthManager)
        auth.get_api_key.return_value = FAKE_KEY
        auth.get_project_id.return_value = "p"
        auth.check_base_url.return_value = f"http://127.0.0.1:{server.port}"
        client = DeepgramClient(Mock(spec=Config), auth)
        with pytest.raises(TransportError) as info:
            list(client.speak_text_stream("hello", model="flux-alexis-en"))

    assert info.value.code == "invalid_argument"
    assert info.value.error == f"Deepgram rejected the request (HTTP 400): {REASON}"


# Deepgram's error responses repeat Vary (staging and production alike).
DEEPGRAM_HEADERS = (
    b"Vary: origin\r\n"
    b"Vary: access-control-request-method\r\n"
    b"Vary: access-control-request-headers\r\n"
)


@pytest.mark.parametrize("mode", ["async", "sync"])
@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("400 Bad Request", "invalid_argument"),
        ("401 Unauthorized", "auth_invalid"),
        ("403 Forbidden", "auth_forbidden"),
    ],
)
def test_repeated_headers_still_map_by_status(mode, status, code):
    reason = (
        "Requested model 'flux-general-en-v9.9' is not available. "
        "You could try the 'flux-general-en' model."
    )
    with _Refusing(
        status=status, body=_deepgram_body(reason), headers=DEEPGRAM_HEADERS
    ) as server:
        err = OPENERS[mode](server.url)

    assert isinstance(err, TransportError)
    assert err.code == code
    if code == "invalid_argument":
        assert err.error == f"Deepgram rejected the request (HTTP 400): {reason}"


def test_repeated_headers_keep_the_ones_that_matter():
    """Retry-After and dg-request-id are still read next to a repeated Vary."""
    with _Refusing(
        status="429 Too Many Requests",
        headers=DEEPGRAM_HEADERS + b"Retry-After: 7\r\n",
    ) as server:
        err = _open_async(server.url)
    assert isinstance(err, TransportError)
    assert err.details == {"http_status": 429, "retry_after": 7}

    with _Refusing(
        status="503 Service Unavailable",
        headers=DEEPGRAM_HEADERS + b"dg-request-id: req-123\r\n",
    ) as server:
        err = _open_async(server.url)
    assert isinstance(err, TransportError)
    assert err.details == {"http_status": 503, "request_id": "req-123"}
