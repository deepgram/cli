"""Connections that never follow a redirect, and report a failed open.

Every live socket the CLI opens (``dg listen`` streaming, ``dg speak`` with
Flux) carries the API key in its upgrade request and then sends the user's
audio or text. The host it goes to has passed the host check in
:mod:`deepctl_core.hosts`; a redirect would send the session somewhere
else. Depending on the websockets version, a 3xx on the upgrade is either
followed with the same headers (14 and 15, the key included), followed
without the key (16 and later, the data still goes), or raised. These
helpers turn every 3xx into :class:`RedirectRefused` before a second
connection is opened. REST calls through the shared client don't follow
redirects either; :func:`deepctl_core.transport.for_status` maps their 3xx
to the same :class:`RedirectRefused`.

Any other status the server refuses the upgrade with (a 400 for a model
name it doesn't serve, a 401 for a bad key, a 5xx) maps through the same
table to a coded :class:`~deepctl_core.transport.TransportError`, so every
command that opens a socket here reports it alike: the status, the
server's reason (made safe to print, the key scrubbed) and, under a
machine format, an error document on stdout. An open that never got an
answer maps the same way: DNS, a refused or reset connection and TLS to
``network_unavailable``, no handshake within the open timeout to
``timeout``.
"""

from __future__ import annotations

from typing import Any

from .transport import RedirectRefused, redirect_refused

# The error and its wording live in transport (one redirect refusal for
# REST and WebSocket); re-exported here for the connect helpers' callers.
__all__ = [
    "RedirectRefused",
    "connect_async",
    "connect_sync",
    "redirect_refused",
]


def _secrets(headers: dict[str, str]) -> tuple[str, ...]:
    """The credential in ``Authorization`` (``Token <key>``, ``Bearer
    <jwt>``), for scrubbing from what the server says back."""
    for name, value in headers.items():
        if name.lower() == "authorization":
            credential = value.split(None, 1)[-1].strip() if value else ""
            return (credential,) if credential else ()
    return ()


def _coded(
    url: str,
    exc: BaseException,
    *,
    command: str,
    payload: str,
    secrets: tuple[str, ...] = (),
    timeout_s: float | None = None,
) -> BaseException:
    """The coded error for an open of ``url`` that raised ``exc``, else
    ``exc`` itself.

    A 3xx is ``RedirectRefused``; any other refused status maps by its
    HTTP status; DNS, connect and TLS failures, and a handshake that took
    longer than ``timeout_s``, map as they do for REST.
    """
    from websockets.exceptions import InvalidStatus

    if isinstance(exc, InvalidStatus) and 300 <= exc.response.status_code < 400:
        return redirect_refused(
            url,
            exc.response.headers.get("Location"),
            command=command,
            payload=payload,
        )
    from urllib.parse import urlsplit

    from .transport import map_ws_open

    parts = urlsplit(url)
    mapped = map_ws_open(
        exc, secrets, host=parts.hostname, path=parts.path, timeout_s=timeout_s
    )
    return exc if mapped is None else mapped


async def open_async(
    url: str,
    headers: dict[str, str],
    *,
    command: str,
    payload: str,
    **options: Any,
) -> Any:
    """Open ``url`` and return the connection, refusing any redirect.

    Needs websockets 13.0 or later (its asyncio client); the sync variant
    works with anything the Deepgram SDK accepts. ``options`` go to
    websockets' ``connect`` (``close_timeout``, ``compression`` and so on);
    ``open_timeout`` defaults to ``transport.WS_OPEN_TIMEOUT_S``. A failed
    open raises a coded ``TransportError`` (see ``_coded``).

    ``command`` and ``payload`` name the command and what it would have
    sent, for the error: "dg listen" and "audio", for example.
    """
    from websockets.asyncio.client import connect

    from .transport import WS_OPEN_TIMEOUT_S

    secrets = _secrets(headers)
    timeout_s = options.setdefault("open_timeout", WS_OPEN_TIMEOUT_S)

    def refuse(exc: BaseException) -> BaseException:
        return _coded(
            url,
            exc,
            command=command,
            payload=payload,
            secrets=secrets,
            timeout_s=timeout_s,
        )

    class _NoRedirect(connect):
        # websockets 13.1 and later call this on a failed handshake and
        # follow whatever URI it returns; 13.0 never follows.
        def process_redirect(self, exc: Exception) -> Exception | str:
            result = refuse(exc)
            return result if isinstance(result, Exception) else exc

    try:
        return await _NoRedirect(url, additional_headers=headers, **options)
    except Exception as exc:
        refused = refuse(exc)
        if refused is exc:
            raise
        raise refused from exc


class _AsyncOpen:
    """``async with`` wrapper around :func:`open_async`."""

    def __init__(
        self,
        url: str,
        headers: dict[str, str],
        command: str,
        payload: str,
        options: dict[str, Any],
    ) -> None:
        self._args = (url, headers)
        self._kwargs = dict(options, command=command, payload=payload)
        self._ws: Any = None

    async def __aenter__(self) -> Any:
        self._ws = await open_async(*self._args, **self._kwargs)
        return self._ws

    async def __aexit__(self, *exc_info: Any) -> None:
        await self._ws.close()


def connect_async(
    url: str,
    headers: dict[str, str],
    *,
    command: str,
    payload: str,
    **options: Any,
) -> _AsyncOpen:
    """Open ``url`` for ``async with``, refusing any redirect (see open_async)."""
    return _AsyncOpen(url, headers, command, payload, options)


class _SyncOpen:
    """``with`` wrapper around websockets' sync ``connect``."""

    def __init__(
        self, url: str, headers: dict[str, str], command: str, payload: str
    ) -> None:
        self._url = url
        self._headers = headers
        self._command = command
        self._payload = payload
        self._ws: Any = None

    def _refuse(self, exc: BaseException) -> BaseException:
        return _coded(
            self._url,
            exc,
            command=self._command,
            payload=self._payload,
            secrets=_secrets(self._headers),
        )

    def __enter__(self) -> Any:
        from websockets.sync import client

        connecter: Any = getattr(client, "reconnect", None)
        try:
            if connecter is not None and hasattr(connecter, "process_redirect"):
                # From 17.1, sync connect() runs a ``reconnect`` object that
                # follows redirects; open through a subclass that doesn't.
                refuse = self._refuse

                class _NoRedirect(connecter):  # type: ignore[misc]
                    def process_redirect(self, exc: Exception) -> Exception | str:
                        result = refuse(exc)
                        return result if isinstance(result, Exception) else exc

                self._ws = _NoRedirect(
                    self._url, additional_headers=self._headers
                ).connect()
                self._ws.pending_legacy_warning = False
            else:
                # Before 17.1, sync connect() never follows a redirect.
                self._ws = client.connect(self._url, additional_headers=self._headers)
        except Exception as exc:
            refused = self._refuse(exc)
            if refused is exc:
                raise
            raise refused from exc
        return self._ws

    def __exit__(self, *exc_info: Any) -> None:
        self._ws.close()


def connect_sync(
    url: str, headers: dict[str, str], *, command: str, payload: str
) -> _SyncOpen:
    """Open ``url`` for ``with``, refusing any redirect (see connect_async)."""
    return _SyncOpen(url, headers, command, payload)
