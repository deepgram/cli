"""Unified listen/transcribe command for deepctl.

Handles all Deepgram STT modes from a single entry point:
  - Pre-recorded file      dg listen audio.mp3
  - Pre-recorded URL       dg listen https://example.com/audio.mp3
  - Live microphone        dg listen --mic
  - Live stdin stream      dg listen --encoding linear16 < audio.raw
                           ffmpeg ... | dg listen --encoding linear16
  - Explicit stdin         dg listen -

`dg transcribe` is registered as an alias to this command.
"""

from __future__ import annotations

import json
import os
import signal
import struct
import sys
import threading
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode, urlsplit

import click
from deepctl_core import (
    AuthManager,
    BaseCommand,
    BaseResult,
    CodedErrorResult,
    Config,
    DeepgramClient,
)
from deepctl_core.hosts import CredentialHostError
from deepctl_core.output import (
    _agentic,
    agent_mode,
    format_source,
    get_output_format,
    print_error,
    print_hint,
    print_info,
    print_warning,
)
from deepctl_core.sagemaker import (
    SageMakerTransportError,
    create_sagemaker_client,
    endpoint_name,
    region_name,
)
from deepctl_core.signals import reader_gone
from rich.console import Console
from rich.markup import escape
from rich.prompt import Confirm, Prompt
from rich.table import Table

from . import messages as msg
from .captions import (
    StreamingCaptionWriter,
    captions_from_prerecorded,
    captions_from_words,
)
from .formatters import (
    extract_plain_transcript,
    extract_sentiment,
    extract_summary,
    extract_topics,
    format_diarized_transcript,
    format_diarized_words,
)
from .models import ListenCodedError, ListenResult

if TYPE_CHECKING:
    import asyncio

    from . import live

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# Status messages → stderr so stdout stays clean for transcript piping
status = Console(stderr=True)
# Structured output (table, json) → stdout
out = Console()


# Flux STT (listen v2) only recognises these two --redact values; the v1 REST
# vocabulary ("pci", "ssn", …) earns an opaque HTTP 400 from the v2 endpoint.
_FLUX_REDACT = ("numbers", "aggressive_numbers")

# --timeout's default: a large file can take minutes to upload and process.
_PRERECORDED_TIMEOUT_S = 300.0
# One instance, so `dg transcribe` (an alias) has equal arguments.
_TIMEOUT_TYPE = click.FloatRange(min=1)


def _is_url(s: str) -> bool:
    # Schemes are case-insensitive: HTTPS://... is a URL, not a file path.
    return s[:8].lower().startswith(("http://", "https://"))


def _ws_base(client: DeepgramClient) -> str:
    """Build the WebSocket base URL from the configured profile.

    Goes through the same host check as every path that sends the key.
    """
    base = str(client.auth_manager.check_base_url()).rstrip("/")
    scheme, sep, rest = base.partition("://")
    if not sep:
        return f"wss://{base}"
    return f"{'ws' if scheme.lower() in ('http', 'ws') else 'wss'}://{rest}"


def _socket_headers(api_key: str | None) -> dict[str, str]:
    """What a live stream's WebSocket open carries: the transport's request
    headers. The host was checked when the URL was built (``_ws_base``)."""
    from deepctl_core import transport

    return transport.request_headers(api_key or "")


# asyncio (and with it ssl) loads only when a live stream starts, so
# `dg listen --help` and the prerecorded path don't import it.
# The live engine imports asyncio, so it loads lazily too.
def __getattr__(name: str) -> Any:
    if name == "asyncio":
        import asyncio

        return asyncio
    if name == "live":
        from . import live

        return live
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# DEEPCTL_LISTEN_JSON=sdk: prerecorded -o json prints the SDK's model of
# the response (0.4.0's shape) instead of the server's body. Through 0.6.x.
_LISTEN_JSON_ENV = "DEEPCTL_LISTEN_JSON"
_listen_json_warned = False


def _sdk_json() -> bool:
    """True when ``DEEPCTL_LISTEN_JSON=sdk`` asks for 0.4.0's JSON shape.
    Any other non-empty value is ignored with one warning."""
    global _listen_json_warned
    value = os.environ.get(_LISTEN_JSON_ENV, "")
    if value.strip().lower() == "sdk":
        return True
    if value and not _listen_json_warned:
        _listen_json_warned = True
        print_warning(
            msg.W_LISTEN_JSON_UNKNOWN.format(value=escape(value)),
            stderr=True,
            ignore_quiet=True,
        )
    return False


def _passthrough_body(client: DeepgramClient) -> bool:
    """True when the prerecorded result is read as the server's body.

    For ``-o json``, ``-o yaml`` and ``-o text`` (asked for or implied),
    unless ``DEEPCTL_LISTEN_JSON=sdk`` asks for the SDK's shape or the
    client goes through a backend other than plain REST.
    """
    if get_output_format() not in ("json", "yaml", "text"):
        return False
    backend = getattr(getattr(client, "transport", None), "backend", None)
    if getattr(backend, "name", None) != "rest":
        return False
    return not _sdk_json()


# Agent-mode compaction: a result over 64 KiB is saved to a
# file and stdout gets a summary with a preview of at most 2 KiB.
COMPACT_THRESHOLD = 65536
COMPACT_PREVIEW_BYTES = 2048


def _human_bytes(n: int) -> str:
    """``{full_result_bytes_human}``: decimal units, one decimal."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f} MB"
    return f"{n / 1000:.1f} KB"


def _root_full_output() -> bool:
    """The root ``dg --full-output``, which the root group keeps in
    ``ctx.meta``."""
    from deepctl_core.result_store import FULL_OUTPUT_META

    ctx = click.get_current_context(silent=True)
    return bool(ctx is not None and ctx.meta.get(FULL_OUTPUT_META))


def _served_model(info: Any) -> str | None:
    """The resolved model name in a Flux ``model_info`` value, or None.

    The server sends a list holding one ``{uuid, name}`` entry, and leaves
    the field out when it has nothing to report. The name is server text
    bound for a terminal and for the result, so a character that isn't
    printable (a newline, ESC) is replaced.
    """
    if not isinstance(info, list):
        return None
    for entry in info:
        name = entry.get("name") if isinstance(entry, dict) else None
        if isinstance(name, str):
            cleaned = "".join(ch if ch.isprintable() else "?" for ch in name).strip()
            if cleaned:
                return cleaned
    return None


def _live_engine() -> Any:
    """The live engine module, imported on first use (it loads asyncio)."""
    from . import live

    return live


def _yaml_text(payload: Any) -> str:
    import yaml

    return str(yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))


def _silence_stdout() -> None:
    """Point fd 1 at the null device after a failed write, so the flush
    at exit doesn't fail again (as ``live.silence_stdout``, without
    importing the live engine)."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
        os.close(devnull)
    except OSError:
        pass


def _stdout_is_tty() -> bool:
    try:
        return sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _parse_body(body: bytes) -> dict[str, Any]:
    """The response body as a dict; one that isn't a JSON object is a
    response dg can't read (``network_unavailable``)."""
    from deepctl_core import transport

    try:
        data = json.loads(body)
    except ValueError:
        raise transport.unreadable_body() from None
    if not isinstance(data, dict):
        raise transport.unreadable_body()
    return data


def _machine_format() -> bool:
    """True when live transcript lines stay off stdout: a machine format
    that was asked for (``-o json``/``-o yaml``) or chosen because of a hard
    AI-agent signal. The final result is then the only payload.
    JSON implied by soft detection alone (CI, cron, no TERM) keeps 0.4.0's
    live lines, since those pipelines read stdout as a stream."""
    return get_output_format() in ("json", "yaml") and format_source() in (
        "explicit",
        "hard_agent",
    )


_freeze_registered = False


def _freeze_at_exit() -> None:
    """At interpreter exit, move every live object out of the collector's
    reach. The final collection then takes a few ms instead of about 100,
    so dg exits right after the server's close (plan T23). Registered with
    atexit, so a long-lived host that runs the command is unaffected."""
    global _freeze_registered
    if _freeze_registered:
        return
    _freeze_registered = True
    import atexit
    import gc

    atexit.register(gc.freeze)


def _stdin_fd() -> int:
    """The descriptor live stdin streaming reads (a seam for tests)."""
    return 0


def _prog() -> str:
    """The program name to show in messages and ``next_step``.

    The bare name when it resolves on PATH to the running executable;
    otherwise ``dg``.
    """
    import shutil

    try:
        argv0 = sys.argv[0]
        name = os.path.basename(argv0)
        if name in ("dg", "deepgram", "deepctl"):
            found = shutil.which(name)
            if found and os.path.realpath(found) == os.path.realpath(argv0):
                return name
    except Exception:
        pass
    return "dg"


def _finish_keys() -> str:
    """The keys that end typed input: Ctrl+D doesn't in a Windows console."""
    return "Ctrl+Z, then Enter," if sys.platform == "win32" else "Ctrl+D"


def _mic_denied_text() -> str:
    """The microphone was refused: what happened, what to do, and where
    that setting lives on this OS."""
    hint = msg.A_MIC_DENIED if (_agentic or agent_mode()) else msg.H_MIC_DENIED
    lines = [msg.E_MIC_DENIED.format(prog=_prog()), hint]
    if sys.platform == "darwin":
        lines.append("macOS: System Settings → Privacy & Security → Microphone")
    elif sys.platform == "win32":
        lines.append(
            "Windows: Settings → Privacy & security → Microphone, and turn on "
            "'Let desktop apps access your microphone'"
        )
    return "\n".join(lines)


async def _cancel_and_drain(*tasks: asyncio.Task[Any]) -> None:
    """Cancel tasks and consume their terminal exceptions during teardown."""
    for task in tasks:
        if not task.done():
            task.cancel()
    for task in tasks:
        try:
            await task
        except BaseException:
            pass


class ListenCommand(BaseCommand):
    """Unified speech-to-text command supporting files, URLs, mic, and streams."""

    name = "listen"
    help = (
        "Speech-to-text: transcribe files, URLs, microphone, and live streams.\n\n"
        "Source is auto-detected: pass a file path or URL as the first argument,\n"
        "use --mic for live microphone, pipe audio via stdin, or run with no\n"
        "arguments for interactive source selection."
    )
    short_help = "Speech-to-text"

    requires_auth = True
    requires_project = False
    ci_friendly = True
    # -o text: the transcript alone (files, URLs and live streams).
    extra_output_formats = ("text",)

    #: Live transcript lines go to stdout; False under a machine format.
    _echo: bool = True
    #: ``--verbose``: under a machine format, finals go to stderr as INFO.
    _verbose: bool = False
    #: Host of the live socket, for network_unavailable details.
    _ws_host: str = ""
    #: Set after a SIGTERM drain; exit_code_for re-raises it.
    _reraise_signal: int | None = None
    #: The finals kept by the last live session, for a late stdout failure.
    _live_kept: dict[str, Any] | None = None
    #: Writing the final result to stdout failed; the run exits 1.
    _output_failed: bool = False
    #: --full-output (here or on the root): never compact the result.
    _full_output: bool = False

    examples = [
        "dg listen audio.mp3",
        "dg listen https://example.com/call.mp3 --diarize",
        "dg listen --mic --model nova-3 --interim",
        "dg listen audio.mp3 --diarize --summarize --save-to transcript.txt",
        "dg listen call.wav --redact numbers --numerals",
        "dg listen --mic --model flux-general-en --redact aggressive_numbers",
        "dg -o json listen audio.mp3 | jq '.results.channels[0].alternatives[0].transcript'",
        "ffmpeg -i video.mp4 -f s16le -ar 16000 -ac 1 - | dg listen --encoding linear16",
        "dg listen -  # read raw audio from stdin interactively",
    ]
    agent_help = (
        "Unified speech-to-text command. Auto-detects input mode from the SOURCE "
        "argument (file path or URL), --mic flag, or stdin pipe. Supports diarization "
        "(--diarize), summarization (--summarize), topic detection (--topics), "
        "smart formatting, and all Deepgram models. Use `dg -o json listen ...` for "
        "machine-readable output of the full Deepgram API response. `dg transcribe` "
        "is a hidden, deprecated alias."
    )

    def get_arguments(self) -> list[dict[str, Any]]:
        return [
            # ── Source ────────────────────────────────────────────────
            {
                "name": "source",
                "help": (
                    "Audio file path, URL, or '-' for stdin. "
                    "Omit to use --mic or for interactive selection."
                ),
                "required": False,
                "default": None,
            },
            {
                "names": ["--mic"],
                "help": (
                    "Use microphone for live transcription "
                    "(requires: pip install 'deepctl-cmd-listen[mic]')"
                ),
                "is_flag": True,
                "is_option": True,
            },
            {
                "names": ["--sagemaker-endpoint"],
                "help": (
                    "Stream through this Amazon SageMaker endpoint using AWS "
                    "credentials (or set SAGEMAKER_ENDPOINT_NAME). Requires "
                    "Python 3.12+ and deepctl[sagemaker]."
                ),
                "type": str,
                "is_option": True,
            },
            {
                "names": ["--sagemaker-region"],
                "help": "AWS region for --sagemaker-endpoint (default: AWS_REGION or us-west-2)",
                "type": str,
                "is_option": True,
            },
            # ── Model ─────────────────────────────────────────────────
            {
                "names": ["--model", "-m"],
                "help": "Deepgram model to use (default: nova-3)",
                "type": str,
                "is_option": True,
                "default": "nova-3",
            },
            {
                "names": ["--language", "-l"],
                "help": "Language code, e.g. en-US, es-ES (default: en-US)",
                "type": str,
                "is_option": True,
                "default": "en-US",
            },
            # ── Features (all modes) ──────────────────────────────────
            {
                "names": ["--diarize"],
                "help": "Label speakers in output as [Speaker 0], [Speaker 1], …",
                "is_flag": True,
                "is_option": True,
            },
            {
                "names": ["--smart-format"],
                "help": "Enable smart formatting — numbers, dates, punctuation (default: on)",
                "is_flag": True,
                "is_option": True,
                "default": True,
            },
            {
                "names": ["--punctuate"],
                "help": "Add punctuation (default: on)",
                "is_flag": True,
                "is_option": True,
                "default": True,
            },
            # ── Features (pre-recorded only) ──────────────────────────
            {
                "names": ["--summarize"],
                "help": "Generate a summary (pre-recorded only)",
                "is_flag": True,
                "is_option": True,
            },
            {
                "names": ["--topics"],
                "help": "Detect topics (pre-recorded only)",
                "is_flag": True,
                "is_option": True,
            },
            {
                "names": ["--sentiment"],
                "help": "Analyse sentiment (pre-recorded only)",
                "is_flag": True,
                "is_option": True,
            },
            {
                "names": ["--redact"],
                "help": (
                    "Redact sensitive content. Flux STT (v2) accepts 'numbers' or "
                    "'aggressive_numbers'; v1 models also accept 'pci', 'ssn', "
                    "etc. Repeatable on v1 (e.g. --redact pci --redact numbers). "
                    "Applies to files and live streams."
                ),
                "type": str,
                "multiple": True,
                "is_option": True,
            },
            {
                "names": ["--numerals"],
                "help": (
                    "Convert spoken numbers to digits ('four twenty' -> '420'). "
                    "Applies to files and live streams."
                ),
                "is_flag": True,
                "is_option": True,
            },
            # ── Live streaming options ────────────────────────────────
            {
                "names": ["--interim"],
                "help": "Show partial results as they arrive (live streaming only)",
                "is_flag": True,
                "is_option": True,
            },
            {
                "names": ["--encoding"],
                "help": (
                    "Raw audio encoding for stdin streams "
                    "(e.g. linear16, mulaw, opus). Auto-detect skips this."
                ),
                "type": str,
                "is_option": True,
            },
            {
                "names": ["--sample-rate"],
                "help": "Sample rate in Hz for raw stdin streams (default: 16000)",
                "type": int,
                "is_option": True,
                "default": 16000,
            },
            {
                "names": ["--channels"],
                "help": "Number of audio channels (default: 1)",
                "type": int,
                "is_option": True,
                "default": 1,
            },
            # ── Output options ────────────────────────────────────────
            {
                "names": ["--save-to", "-s"],
                "help": "Save transcript (or caption file) to a path",
                "type": str,
                "is_option": True,
            },
            {
                "names": ["--probe"],
                "help": "Run ffprobe analysis before transcribing (local files only)",
                "is_flag": True,
                "is_option": True,
            },
            {
                "names": ["--no-validate"],
                "help": "Skip source validation (faster, but less helpful errors)",
                "is_flag": True,
                "is_option": True,
            },
            {
                "names": ["--check-url"],
                "help": (
                    "Check that the URL responds before transcribing: a HEAD "
                    "request, then a 1-byte GET if needed. Sends no Deepgram "
                    "API key."
                ),
                "is_flag": True,
                "is_option": True,
            },
            {
                "names": ["--timeout"],
                "help": (
                    "Seconds to wait at each step (connecting, sending, the "
                    "response) before giving up. Not a limit on the whole run. "
                    "Default: 300. Files and URLs only."
                ),
                "type": _TIMEOUT_TYPE,
                "is_option": True,
            },
            {
                "names": ["--full-output"],
                "help": (
                    "In an AI agent session, print a large result in full "
                    "instead of saving it to a file and printing a summary."
                ),
                "is_flag": True,
                "is_option": True,
            },
            # ── Caption output ────────────────────────────────────────
            {
                "names": ["--webvtt"],
                "help": (
                    "Output WebVTT captions instead of plain transcript. "
                    "In live mode, entries are printed as they arrive. "
                    "Mutually exclusive with --srt."
                ),
                "is_flag": True,
                "is_option": True,
            },
            {
                "names": ["--srt"],
                "help": (
                    "Output SRT captions instead of plain transcript. "
                    "In live mode, entries are printed as they arrive. "
                    "Mutually exclusive with --webvtt."
                ),
                "is_flag": True,
                "is_option": True,
            },
        ]

    def uses_external_auth(self, **kwargs: Any) -> bool:
        """SageMaker signs streams with AWS credentials, not a Deepgram key."""
        return endpoint_name(kwargs.get("sagemaker_endpoint")) is not None

    # ── Entry point ────────────────────────────────────────────────────

    def pre_auth_check(self, config: Config, **kwargs: Any) -> Any | None:
        """Under a hard AI-agent signal, refuse a run with no source.

        Without SOURCE or --mic, a non-TTY stdin would be streamed until an
        end of input that may never come. Agents name stdin with ``-``
        explicitly. Runs before authentication, so nothing is sent.
        """
        if kwargs.get("source") is not None or kwargs.get("mic"):
            return None
        if not agent_mode():
            return None
        prog = _prog()
        text = msg.E_LISTEN_NO_SOURCE.format(prog=prog)
        print_error(escape(text))
        print_hint(escape(msg.H_LISTEN_NO_SOURCE))
        return ListenCodedError(
            error=text,
            code=msg.CODE_INVALID_ARGUMENT,
            hint=msg.H_LISTEN_NO_SOURCE,
            next_step=f"{prog} {self.name} --help",
        )

    def handle(
        self,
        config: Config,
        auth_manager: AuthManager,
        client: DeepgramClient,
        **kwargs: Any,
    ) -> BaseResult | CodedErrorResult:
        source: str | None = kwargs.get("source")
        use_mic: bool = kwargs.get("mic", False)
        guided_flow = False
        self._full_output = bool(kwargs.get("full_output")) or _root_full_output()
        self._verbose = config.get("output.verbose", False) is True

        # ── Resolve mode ───────────────────────────────────────────────
        if source == "-":
            mode = "stream_stdin"
            source = None
        elif source and _is_url(source):
            mode = "prerecorded_url"
        elif source:
            mode = "prerecorded_file"
        elif use_mic:
            mode = "stream_mic"
        elif not sys.stdin.isatty():
            mode = "stream_stdin"
        elif _agentic:
            return BaseResult(
                status="error",
                message=(
                    "No audio source. Pass a file/URL as SOURCE, use --mic, "
                    "pipe audio via stdin, or use '-' to read stdin explicitly."
                ),
            )
        else:
            selected_mode, selected_source = self._interactive_select_source()
            if not selected_mode:
                return BaseResult(status="cancelled", message="Cancelled.")
            mode = selected_mode
            source = selected_source
            guided_flow = True

        # ── Gather options ─────────────────────────────────────────────
        model = kwargs.get("model") or "nova-3"
        language = kwargs.get("language") or "en-US"
        sagemaker_endpoint = endpoint_name(kwargs.get("sagemaker_endpoint"))
        sagemaker_region = region_name(kwargs.get("sagemaker_region"))

        # flux-* models require listen.v2; everything else uses v1.
        api_version = 2 if model.startswith("flux-") else 1
        diarize = kwargs.get("diarize", False)
        smart_format = kwargs.get("smart_format", True)
        punctuate = kwargs.get("punctuate", True)
        summarize = kwargs.get("summarize", False)
        topics = kwargs.get("topics", False)
        sentiment = kwargs.get("sentiment", False)
        interim = kwargs.get("interim", False)
        # --redact is repeatable (click multiple=True → tuple). Normalise so the
        # rest of the flow always sees a tuple: click gives (), direct callers
        # (tests) may pass a bare string or None.
        _redact_raw = kwargs.get("redact")
        if _redact_raw is None:
            redact: tuple[str, ...] = ()
        elif isinstance(_redact_raw, str):
            redact = (_redact_raw,) if _redact_raw else ()
        else:
            redact = tuple(_redact_raw)
        numerals = kwargs.get("numerals", False)
        encoding = kwargs.get("encoding")
        sample_rate = kwargs.get("sample_rate") or 16000
        channels = kwargs.get("channels")
        if channels is None:
            channels = 1
        if channels < 1:
            raise click.ClickException("--channels must be at least 1.")

        # Flux STT (listen v2) is turn-based and has no diarization; --diarize
        # is dropped from the v2 param set (sending it earns an HTTP 400). It
        # defaults to False, so if it's set the user asked for it explicitly —
        # say we're ignoring it rather than letting it vanish silently.
        # (smart_format / punctuate default to True and can't be told apart
        # from an explicit flag, so they stay silent; --interim still gates
        # client-side display.)
        if api_version >= 2 and diarize:
            print_warning(
                "Flux models don't support --diarize, so it was ignored.",
                stderr=True,
                ignore_quiet=True,
            )
            diarize = False
        save_to = kwargs.get("save_to")
        probe = kwargs.get("probe", False)
        no_validate = kwargs.get("no_validate", False)
        check_url = kwargs.get("check_url", False)
        if check_url and mode != "prerecorded_url":
            raise click.UsageError("--check-url works only with a URL source.")
        if check_url and no_validate:
            raise click.UsageError("--check-url can't be used with --no-validate.")
        timeout: float | None = kwargs.get("timeout")
        if timeout is not None and mode in ("stream_mic", "stream_stdin"):
            raise click.UsageError(
                "--timeout applies only to a file or URL source, not to --mic or stdin."
            )

        # Flux STT (listen v2) is streaming-only — there is no v2 pre-recorded
        # REST endpoint, so a file/URL routes to /v1/listen and the server
        # rejects it ("Flux models are not supported on /v1/listen") wrapped in
        # a header dump. Say so up front instead.
        if (
            api_version >= 2
            and not sagemaker_endpoint
            and mode in ("prerecorded_file", "prerecorded_url")
        ):
            raise click.ClickException(
                f"Flux models ({model}) are streaming-only and can't "
                "transcribe a file or URL. Use a live source (--mic, or - for "
                "stdin), or pick another model (e.g. nova-3) for recorded "
                "audio."
            )

        if api_version >= 2 and channels != 1:
            raise click.ClickException(
                f"Flux models stream mono audio only: use --channels 1, not {channels}."
            )

        # Flux STT (listen v2) only accepts a narrow --redact vocabulary; the
        # v1 values ("pci", "ssn", …) come back as an opaque HTTP 400. Validate
        # up front, mirroring how `speak` guards its Flux-only flags.
        if api_version >= 2:
            bad = [r for r in redact if r not in _FLUX_REDACT]
            if bad:
                allowed = " or ".join(f"'{v}'" for v in _FLUX_REDACT)
                raise click.ClickException(
                    f"Flux models accept only {allowed} for --redact, not "
                    f"{', '.join(bad)}."
                )

        # ── Caption format ─────────────────────────────────────────────
        want_webvtt = kwargs.get("webvtt", False)
        want_srt = kwargs.get("srt", False)
        if want_webvtt and want_srt:
            return BaseResult(
                status="error",
                message="--webvtt and --srt are mutually exclusive. Use one or the other.",
            )
        caption_format: str | None = (
            "webvtt" if want_webvtt else ("srt" if want_srt else None)
        )
        # Diarization makes captions more useful — auto-enable when captioning
        if caption_format and not diarize:
            diarize = False  # keep explicit — user can add --diarize themselves

        if guided_flow and mode in ("prerecorded_file", "prerecorded_url"):
            diarize, summarize, topics, sentiment = self._interactive_features()

        if sagemaker_endpoint:
            if mode == "prerecorded_url":
                raise click.ClickException(
                    "SageMaker supports only bidirectional streaming input. "
                    "Pass a local file, stdin, or --mic; URLs require the "
                    "Deepgram Cloud pre-recorded API."
                )
            unsupported = [
                name
                for name, enabled in (
                    ("--summarize", summarize),
                    ("--topics", topics),
                    ("--sentiment", sentiment),
                    ("--probe", probe),
                )
                if enabled
            ]
            if unsupported:
                raise click.ClickException(
                    f"{', '.join(unsupported)} is not available through SageMaker "
                    "streaming. These are pre-recorded REST features."
                )
            if caption_format:
                raise click.ClickException(
                    "--webvtt and --srt are not available through SageMaker "
                    "streaming. Use the structured transcript output instead."
                )
            return self._stream_sagemaker(
                endpoint=sagemaker_endpoint,
                region=sagemaker_region,
                source=source,
                mode=mode,
                model=model,
                language=language,
                api_version=api_version,
                diarize=diarize,
                smart_format=smart_format,
                punctuate=punctuate,
                interim=interim,
                redact=redact,
                numerals=numerals,
                encoding=encoding,
                sample_rate=sample_rate,
                channels=channels,
                save_to=save_to,
                caption_format=caption_format,
            )

        # ── Dispatch ───────────────────────────────────────────────────
        if mode == "prerecorded_file":
            assert source is not None
            return self._prerecorded(
                client,
                source,
                is_url=False,
                model=model,
                language=language,
                api_version=api_version,
                diarize=diarize,
                smart_format=smart_format,
                punctuate=punctuate,
                summarize=summarize,
                topics=topics,
                sentiment=sentiment,
                redact=redact,
                numerals=numerals,
                save_to=save_to,
                probe=probe,
                no_validate=no_validate,
                caption_format=caption_format,
                config=config,
                timeout_s=timeout or _PRERECORDED_TIMEOUT_S,
            )
        elif mode == "prerecorded_url":
            assert source is not None
            return self._prerecorded(
                client,
                source,
                is_url=True,
                model=model,
                language=language,
                api_version=api_version,
                diarize=diarize,
                smart_format=smart_format,
                punctuate=punctuate,
                summarize=summarize,
                topics=topics,
                sentiment=sentiment,
                redact=redact,
                numerals=numerals,
                save_to=save_to,
                probe=False,
                no_validate=no_validate,
                caption_format=caption_format,
                config=config,
                timeout_s=timeout or _PRERECORDED_TIMEOUT_S,
                check_url=check_url,
            )
        elif mode == "stream_mic":
            return self._stream_mic(
                client,
                model=model,
                language=language,
                api_version=api_version,
                diarize=diarize,
                smart_format=smart_format,
                punctuate=punctuate,
                interim=interim,
                redact=redact,
                numerals=numerals,
                sample_rate=sample_rate,
                channels=channels,
                save_to=save_to,
                caption_format=caption_format,
            )
        else:  # stream_stdin
            return self._stream_stdin(
                client,
                model=model,
                language=language,
                api_version=api_version,
                diarize=diarize,
                smart_format=smart_format,
                punctuate=punctuate,
                interim=interim,
                redact=redact,
                numerals=numerals,
                encoding=encoding,
                sample_rate=sample_rate,
                channels=channels,
                save_to=save_to,
                caption_format=caption_format,
            )

    # ── SageMaker streaming ─────────────────────────────────────────────

    def _stream_sagemaker(
        self,
        *,
        endpoint: str,
        region: str,
        source: str | None,
        mode: str,
        model: str,
        language: str,
        api_version: int,
        diarize: bool,
        smart_format: bool,
        punctuate: bool,
        interim: bool,
        redact: tuple[str, ...],
        numerals: bool,
        encoding: str | None,
        sample_rate: int,
        channels: int,
        save_to: str | None,
        caption_format: str | None,
    ) -> BaseResult:
        """Run Listen over the published SageMaker HTTP/2 transport."""
        import asyncio

        if mode == "prerecorded_file":
            assert source is not None
            if not Path(source).is_file():
                raise click.ClickException(f"File not found: {source}")

        if mode == "stream_mic":
            source_label = "mic"
        elif mode == "stream_stdin":
            source_label = "stdin"
        else:
            source_label = "file"

        if caption_format:
            status.print(
                f"[green]✓[/green] SageMaker streaming {source_label} · Ctrl+C to stop"
            )
        else:
            status.print(
                f"[green]✓[/green] SageMaker streaming {source_label} · "
                f"{model} · endpoint {endpoint}"
            )

        try:
            result = asyncio.run(
                self._sagemaker_listen(
                    endpoint=endpoint,
                    region=region,
                    source=source,
                    mode=mode,
                    model=model,
                    language=language,
                    api_version=api_version,
                    diarize=diarize,
                    smart_format=smart_format,
                    punctuate=punctuate,
                    interim=interim,
                    redact=redact,
                    numerals=numerals,
                    encoding=encoding,
                    sample_rate=sample_rate,
                    channels=channels,
                    caption_format=caption_format,
                )
            )
        except SageMakerTransportError as exc:
            raise click.ClickException(str(exc)) from exc
        except KeyboardInterrupt:
            status.print("\n[yellow]Stopped.[/yellow]")
            result = ListenResult(status="success", source=source_label, mode="live")

        if save_to and result.transcript:
            self._save_transcript(result.transcript, save_to)
            status.print(f"[green]✓[/green] Saved to {save_to}")
            result.saved_to = save_to
        return result

    async def _sagemaker_listen(
        self,
        *,
        endpoint: str,
        region: str,
        source: str | None,
        mode: str,
        model: str,
        language: str,
        api_version: int,
        diarize: bool,
        smart_format: bool,
        punctuate: bool,
        interim: bool,
        redact: tuple[str, ...],
        numerals: bool,
        encoding: str | None,
        sample_rate: int,
        channels: int,
        caption_format: str | None,
    ) -> ListenResult:
        """Send audio and receive transcripts through an SDK transport connection."""
        import asyncio

        from deepgram.core.events import EventType

        client = create_sagemaker_client(endpoint, region)
        params: dict[str, Any] = {"model": model}
        # Containerized files are self-describing (the published SageMaker
        # examples send WAV bytes with no raw-audio params). stdin and mic are
        # raw by default, as are explicitly encoded local files.
        raw_audio = mode != "prerecorded_file" or encoding is not None
        if raw_audio:
            params["encoding"] = encoding or "linear16"
            params["sample_rate"] = str(sample_rate)
        if api_version == 1:
            params.update(
                {
                    "language": language,
                    "smart_format": "true" if smart_format else "false",
                    "punctuate": "true" if punctuate else "false",
                }
            )
            if raw_audio:
                params["channels"] = str(channels)
            if diarize:
                params["diarize"] = "true"
            if interim:
                params["interim_results"] = "true"
        if redact:
            params["redact"] = list(redact)
        if numerals:
            params["numerals"] = "true"

        transcript: list[str] = []
        errors: list[str] = []
        show_output = get_output_format() == "default"
        v2_turns: dict[Any, str] = {}
        completed_v2_turns: set[Any] = set()
        closed = asyncio.Event()
        source_label = (
            "mic"
            if mode == "stream_mic"
            else "stdin"
            if mode == "stream_stdin"
            else "file"
        )

        def on_message(message: Any) -> None:
            data = self._sagemaker_message_data(message)
            if data.get("type") in ("Error", "FatalError"):
                code = data.get("code") or data.get("event") or "UNKNOWN_ERROR"
                errors.append(
                    f"{code}: {data.get('description') or data.get('message') or data}"
                )
                return
            if api_version == 2:
                turn_index = data.get("turn_index", 0)
                text = str(data.get("transcript") or "")
                if text:
                    v2_turns[turn_index] = text
                event = str(data.get("event") or "")
                if event == "EndOfTurn" and text:
                    if turn_index not in completed_v2_turns:
                        completed_v2_turns.add(turn_index)
                        transcript.append(text)
                        if show_output:
                            print(text, flush=True)
                elif event == "Update" and interim and text and show_output:
                    print(f"\r{text}          ", end="", flush=True)
                return

            channel = data.get("channel") or {}
            alternatives = channel.get("alternatives") or []
            if not alternatives:
                return
            alternative = alternatives[0]
            text = str(alternative.get("transcript") or "")
            if data.get("is_final") and text:
                transcript.append(text)
                if show_output:
                    print(text, flush=True)
            elif interim and text and show_output:
                print(f"\r{text}          ", end="", flush=True)

        def on_error(error: Any) -> None:
            errors.append(str(error))

        def on_close(_: Any) -> None:
            closed.set()

        connection_api = client.listen.v2 if api_version == 2 else client.listen.v1
        async with connection_api.connect(**params) as connection:
            connection.on(EventType.MESSAGE, on_message)
            connection.on(EventType.ERROR, on_error)
            connection.on(EventType.CLOSE, on_close)
            listen_task = asyncio.create_task(connection.start_listening())
            try:
                await asyncio.sleep(0)
                if mode == "prerecorded_file":
                    assert source is not None
                    async for chunk in self._sagemaker_file_chunks(Path(source)):
                        await connection.send_media(chunk)
                elif mode == "stream_stdin":
                    while chunk := await asyncio.to_thread(sys.stdin.buffer.read, 4096):
                        await connection.send_media(chunk)
                else:
                    async for chunk in self._sagemaker_mic_chunks(
                        sample_rate, channels
                    ):
                        await connection.send_media(chunk)
                await connection.send_close_stream()
                close_task = asyncio.create_task(closed.wait())
                done, _ = await asyncio.wait(
                    (listen_task, close_task),
                    timeout=30,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    raise click.ClickException(
                        "Timed out waiting for SageMaker to finish transcription."
                    )
                if not close_task.done():
                    close_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await close_task
                if not listen_task.done():
                    await asyncio.wait_for(listen_task, timeout=5)
            finally:
                if not listen_task.done():
                    listen_task.cancel()
                    await _cancel_and_drain(listen_task)

        if errors:
            raise click.ClickException(f"SageMaker Listen error: {errors[-1]}")
        if api_version == 2:
            for turn_index, text in v2_turns.items():
                if turn_index not in completed_v2_turns:
                    completed_v2_turns.add(turn_index)
                    transcript.append(text)
                    if show_output:
                        print(text, flush=True)
        return ListenResult(
            status="success",
            source=source_label,
            source_path=source or "",
            mode="live",
            model=model,
            language=language,
            diarized=diarize,
            transcript=" ".join(transcript),
            caption_format=caption_format,
        )

    @staticmethod
    def _sagemaker_message_data(message: Any) -> dict[str, Any]:
        """Convert SDK event models without tying imports to the optional extra."""
        if hasattr(message, "model_dump"):
            return cast("dict[str, Any]", message.model_dump(mode="json"))
        if isinstance(message, dict):
            return message
        return cast("dict[str, Any]", vars(message))

    @staticmethod
    async def _sagemaker_file_chunks(source: Path) -> AsyncIterator[bytes]:
        """Yield a local file at WAV real-time cadence for SageMaker streaming.

        The SageMaker transport forwards bytes exactly as the SDK provides
        them; it does not know the source's audio clock. Flux is turn-based and
        expects a live stream, so mirror the transport package's example: keep
        the WAV header, send 8 KiB chunks, and sleep for each chunk's duration.
        Non-WAV files retain the same chunk size but have no trustworthy clock,
        so they stream without an artificial delay.
        """
        import asyncio

        sample_rate: int | None = None
        block_align: int | None = None
        with source.open("rb") as audio:
            header = audio.read(44)
            if header[:4] == b"RIFF" and header[8:12] == b"WAVE" and len(header) >= 34:
                sample_rate = struct.unpack_from("<I", header, 24)[0]
                block_align = struct.unpack_from("<H", header, 32)[0]
            audio.seek(0)
            while chunk := audio.read(8192):
                yield chunk
                if sample_rate and block_align:
                    await asyncio.sleep(len(chunk) / block_align / sample_rate)

    async def _sagemaker_mic_chunks(
        self, sample_rate: int, channels: int
    ) -> AsyncIterator[bytes]:
        """Yield microphone frames without a WebSocket-specific dependency."""
        import asyncio

        import numpy as np
        import sounddevice as sd

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes] = asyncio.Queue()

        def callback(indata: Any, frames: int, time: Any, status_info: Any) -> None:
            if status_info:
                status.print(f"[yellow]Audio warning: {status_info}[/yellow]")
            loop.call_soon_threadsafe(queue.put_nowait, bytes(indata))

        stream = sd.RawInputStream(
            samplerate=sample_rate,
            channels=channels,
            dtype=np.int16,
            callback=callback,
            blocksize=int(sample_rate * 0.1),
        )
        stream.start()
        try:
            while True:
                yield await queue.get()
        finally:
            stream.stop()
            stream.close()

    # ── Interactive helpers ────────────────────────────────────────────

    def _interactive_select_source(
        self,
    ) -> tuple[str | None, str | None]:
        """Prompt the user to pick an audio source. Returns (mode, source_path)."""
        status.print()
        status.print("[bold]Select audio source:[/bold]")
        status.print("  [cyan]1[/cyan]  Microphone [dim](live)[/dim]")
        status.print("  [cyan]2[/cyan]  File")
        status.print("  [cyan]3[/cyan]  URL")
        status.print("  [cyan]4[/cyan]  Cancel")
        choice = Prompt.ask(
            "\nSource",
            choices=["1", "2", "3", "4"],
            default="1",
            console=status,
        )
        status.print()

        if choice == "4":
            return None, None
        elif choice == "1":
            return "stream_mic", None
        elif choice == "2":
            path = Prompt.ask("  Audio file path", console=status)
            return "prerecorded_file", path.strip()
        else:
            url = Prompt.ask("  Audio URL", console=status)
            return "prerecorded_url", url.strip()

    def _interactive_features(
        self,
    ) -> tuple[bool, bool, bool, bool]:
        """Ask the user which optional features to enable. Returns (diarize, summarize, topics, sentiment)."""
        status.print("[dim]Optional features (press Enter to skip all):[/dim]")
        diarize = Confirm.ask(
            "  Speaker diarization [Speaker 0] / [Speaker 1] …",
            default=False,
            console=status,
        )
        summarize = Confirm.ask("  Generate summary", default=False, console=status)
        topics = Confirm.ask("  Detect topics", default=False, console=status)
        sentiment = Confirm.ask("  Sentiment analysis", default=False, console=status)
        status.print()
        return diarize, summarize, topics, sentiment

    # ── Pre-recorded handler ───────────────────────────────────────────

    def _prerecorded(
        self,
        client: DeepgramClient,
        source: str,
        *,
        is_url: bool,
        model: str,
        language: str,
        api_version: int,
        diarize: bool,
        smart_format: bool,
        punctuate: bool,
        summarize: bool,
        topics: bool,
        sentiment: bool,
        redact: tuple[str, ...],
        numerals: bool,
        save_to: str | None,
        probe: bool,
        no_validate: bool,
        caption_format: str | None,
        config: Config,
        timeout_s: float = _PRERECORDED_TIMEOUT_S,
        check_url: bool = False,
    ) -> BaseResult | CodedErrorResult:
        from deepctl_shared_utils import (
            probe_file,
            require_ffprobe,
        )
        from deepctl_shared_utils.validation import (
            audio_file_problem,
            display_url,
            output_url,
            scrub_url_text,
            url_problem,
        )

        source_kind = "url" if is_url else "file"
        # A presigned URL carries its token in the query string, and some
        # hosts put one in the path: never show it, nor one passed where a
        # file path was expected. Status lines and errors show the host and
        # the last path segment; the result's source_path keeps the path.
        url_like = is_url or "://" in source
        shown = display_url(source) if url_like else source

        # The file validated (and probed) must be the file uploaded: its
        # identity now, compared again once the upload opens it.
        file_id: tuple[int, int] | None = None
        if not is_url:
            import os

            try:
                st = os.stat(source)
                file_id = (st.st_dev, st.st_ino)
            except OSError:
                pass  # reported below (or by the upload, with --no-validate)

        # ── Validation ─────────────────────────────────────────────────
        if not no_validate:
            # One line per failure, worded here; warnings as WARN lines.
            if is_url:
                # The format only, unless --check-url asks for a HEAD request.
                problem, warnings = url_problem(source, check_accessibility=check_url)
            elif not Path(source).exists():
                problem, warnings = f"File not found: {shown}", []
            else:
                problem, warnings = audio_file_problem(source)
            for warning in warnings:
                print_warning(escape(warning), stderr=True)
            if problem is not None:
                return BaseResult(status="error", message=problem)

        # ── Optional ffprobe analysis ──────────────────────────────────
        probe_info: dict[str, Any] | None = None
        if probe and not is_url:
            if not require_ffprobe(config):
                status.print(
                    "[yellow]Warning:[/yellow] ffprobe not found — skipping probe"
                )
            else:
                probe_result = probe_file(source, config)
                if probe_result:
                    probe_info = probe_result.model_dump(exclude_none=True)
                    self._print_probe_table(probe_result)
                else:
                    status.print(
                        "[yellow]Warning:[/yellow] ffprobe analysis failed — continuing"
                    )

        # ── Build API options ──────────────────────────────────────────
        # Deepgram REST API requires lowercase string booleans ("true"/"false").
        # Python booleans (True/False) serialize as "True"/"False" and are
        # rejected with HTTP 400 INVALID_QUERY_PARAMETER.
        options: dict[str, Any] = {
            "model": model,
            "language": language,
            "smart_format": "true" if smart_format else "false",
            "punctuate": "true" if punctuate else "false",
        }
        if diarize:
            options["diarize"] = "true"
        if summarize:
            options["summarize"] = "true"
        if topics:
            options["topics"] = "true"
        if sentiment:
            options["sentiment"] = "true"
        if redact:
            # Fern's query encoder expands a list into repeated params
            # (redact=pci&redact=numbers) but leaves a tuple unexpanded.
            options["redact"] = list(redact)
        if numerals:
            options["numerals"] = "true"

        # ── Call API ───────────────────────────────────────────────────
        status.print(f"[dim]Transcribing[/dim] {escape(shown)}")
        status.print(f"[dim]Model:[/dim] {model}  [dim]Language:[/dim] {language}")

        from deepctl_core.upload import UploadFileError, coded_result

        # Machine output prints the server's body (-o text, what's in it):
        # read it as sent instead of building the SDK's model of it.
        passthrough = _passthrough_body(client)
        body: bytes | None = None
        result_dict: dict[str, Any] = {}
        try:
            if passthrough:
                body = client.transcribe_body(
                    source,
                    options,
                    is_url=is_url,
                    timeout_s=timeout_s,
                    file_id=file_id,
                )
            elif is_url:
                result_dict = client.transcribe_url(
                    source, options, timeout_s=timeout_s
                )
            else:
                result_dict = client.transcribe_file(
                    source, options, timeout_s=timeout_s, file_id=file_id
                )
        except UploadFileError as e:
            return coded_result(e)
        except FileNotFoundError:  # --no-validate and no such file
            raise click.ClickException(f"File not found: {shown}") from None
        except Exception as e:
            # Raise (not return an error result) so an API rejection — e.g. a
            # --redact value the v1 endpoint refuses — exits non-zero and is
            # visible, rather than printing nothing and exiting 0.
            from deepctl_core.output import print_debug
            from deepctl_core.transport import plain_detail

            # The cause in its own words, never the SDK error's field dump;
            # the whole exception only with --verbose.
            raw = plain_detail(e)
            detail = scrub_url_text(raw, source) if url_like else raw
            print_debug(
                escape(scrub_url_text(repr(e), source) if url_like else repr(e))
            )
            raise click.ClickException(f"Transcription failed: {detail}")

        # Parsed every time: a 2xx body that isn't a whole JSON object (a
        # portal's HTML page, a stream cut short that the decoder didn't
        # notice) is an error, never output. -o json still prints the
        # bytes as read.
        if body is not None:
            result_dict = _parse_body(body)

        # ── Format transcript ──────────────────────────────────────────
        if diarize:
            transcript = format_diarized_transcript(result_dict)
            if not transcript:
                # Fall back to plain if no word data
                transcript = extract_plain_transcript(result_dict)
        else:
            transcript = extract_plain_transcript(result_dict)

        # ── Caption output (WebVTT / SRT) ──────────────────────────────
        captions: str | None = None
        if caption_format:
            try:
                captions = captions_from_prerecorded(result_dict, caption_format)
            except Exception as e:
                status.print(
                    f"[yellow]Warning:[/yellow] Caption generation failed: {e}"
                )

        # ── Save to file ───────────────────────────────────────────────
        if save_to:
            content = captions if captions is not None else transcript
            if content:
                self._save_transcript(content, save_to)
                status.print(f"[green]✓[/green] Saved to {save_to}")

        # ── Metadata ───────────────────────────────────────────────────
        metadata = result_dict.get("metadata", {})
        raw_duration = metadata.get("duration", 0.0)
        duration_seconds = float(raw_duration) if raw_duration else 0.0

        result = ListenResult(
            status="success",
            source=source_kind,
            source_path=output_url(source) if url_like else source,
            mode="prerecorded",
            model=model,
            language=language,
            diarized=diarize,
            transcript=transcript,
            captions=captions,
            caption_format=caption_format,
            saved_to=save_to,
            full_result=result_dict or None,
            probe_info=probe_info,
            duration_seconds=duration_seconds,
        )
        result._body = body
        return result

    # ── Live streaming (mic and stdin) ─────────────────────────────────

    def _stream_mic(
        self,
        client: DeepgramClient,
        *,
        model: str,
        language: str,
        api_version: int,
        diarize: bool,
        smart_format: bool,
        punctuate: bool,
        interim: bool,
        redact: tuple[str, ...],
        numerals: bool,
        sample_rate: int,
        channels: int,
        save_to: str | None,
        caption_format: str | None,
    ) -> BaseResult | ListenCodedError:
        import asyncio

        from . import live

        self._echo = not _machine_format()
        # From here on Ctrl-C ends the mic session, even before the
        # session's own handler is in place (imports, connecting).
        early = live.EarlyStop()
        early.install()
        caption_writer: StreamingCaptionWriter | None = None

        if caption_format:
            caption_writer = StreamingCaptionWriter(caption_format, echo=self._echo)
            note = f"Model: {model} · Language: {language}"
            if diarize:
                note += " · Speaker labels enabled"
            note += " · Ctrl+C to stop"
            try:
                caption_writer.print_header(
                    note=note if caption_format == "webvtt" else None
                )
            except OSError as exc:
                if not reader_gone(exc, sys.stdout):
                    raise
                # Nobody reads the captions (`| head -n1` already exited):
                # end before the microphone opens or any audio is sent.
                early.restore()
                return self._output_closed_early(
                    "mic", model, language, diarize, caption_writer, caption_format
                )
        else:
            status.print(
                f"[green]✓[/green] Listening on microphone · {model} · Ctrl+C to stop"
            )
            if diarize:
                status.print("[dim]Speaker labels enabled[/dim]")

        try:
            _freeze_at_exit()
            return asyncio.run(
                self._ws_mic(
                    client,
                    model=model,
                    language=language,
                    api_version=api_version,
                    diarize=diarize,
                    smart_format=smart_format,
                    punctuate=punctuate,
                    interim=interim,
                    redact=redact,
                    numerals=numerals,
                    sample_rate=sample_rate,
                    channels=channels,
                    caption_writer=caption_writer,
                    caption_format=caption_format,
                    save_to=save_to,
                    early=early,
                )
            )
        except click.ClickException:
            raise
        except CredentialHostError:
            raise
        except Exception as e:
            err = str(e)
            if (
                "Invalid input device" in err
                or "PortAudio" in err
                or "No Default Input" in err
            ):
                return BaseResult(status="error", message=_mic_denied_text())
            return BaseResult(status="error", message=f"Microphone error: {err}")
        finally:
            early.restore()

    async def _ws_mic(
        self,
        client: DeepgramClient,
        *,
        model: str,
        language: str,
        api_version: int,
        diarize: bool,
        smart_format: bool,
        punctuate: bool,
        interim: bool,
        redact: tuple[str, ...],
        numerals: bool,
        sample_rate: int,
        channels: int,
        caption_writer: StreamingCaptionWriter | None = None,
        caption_format: str | None = None,
        save_to: str | None = None,
        early: live.EarlyStop | None = None,
    ) -> BaseResult | ListenCodedError:
        import asyncio

        import sounddevice as sd

        from . import live

        url = self._ws_url(
            client,
            api_version=api_version,
            model=model,
            language=language,
            diarize=diarize,
            smart_format=smart_format,
            punctuate=punctuate,
            interim=interim,
            redact=redact,
            numerals=numerals,
            encoding="linear16",
            sample_rate=sample_rate,
            channels=channels,
        )
        self._ws_host = urlsplit(url).hostname or ""
        api_key = client.auth_manager.get_api_key()
        full_transcript: list[str] = []
        v2_state = self._new_v2_state() if api_version >= 2 else None

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=live.QUEUE_MAX)
        closing = threading.Event()
        buffer = live.DropOldestBuffer(loop, queue, closing)
        stream: Any = None

        def callback(indata: Any, frames: int, t: Any, s: Any) -> None:
            if s and not closing.is_set():
                print_warning(
                    f"Audio warning: {escape(str(s))}",
                    stderr=True,
                    ignore_quiet=True,
                )
            buffer.offer_threadsafe(bytes(indata))

        def start_mic() -> None:
            nonlocal stream
            stream = sd.RawInputStream(
                samplerate=sample_rate,
                channels=channels,
                dtype="int16",
                callback=callback,
                blocksize=live.frame_bytes("linear16", sample_rate, channels)
                // (2 * channels),
            )
            stream.start()

        def on_message(raw: str | bytes) -> None:
            self._handle_ws_message(
                raw,
                full_transcript,
                diarize=diarize,
                interim=interim,
                caption_writer=caption_writer,
                v2_state=v2_state,
                requested_model=model,
            )

        try:
            outcome = await live.run_session(
                url,
                _socket_headers(api_key),
                on_message=on_message,
                queue=queue,
                closing=closing,
                start_source=start_mic,
                keepalive=api_version < 2,
                byte_rate=live.bytes_per_second("linear16", sample_rate, channels),
                stop=early.bind(loop) if early is not None else None,
            )
            if early is not None and outcome.signal is None:
                outcome.signal = early.signum
        finally:
            closing.set()
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass

        if buffer.dropped_buffers:
            rate = live.bytes_per_second("linear16", sample_rate, channels)
            print_warning(
                msg.W_MIC_DROPPED.format(
                    seconds=f"{buffer.dropped_bytes / rate if rate else 0.0:.1f}"
                ),
                stderr=True,
            )
        return self._finish_live(
            outcome,
            source="mic",
            model=model,
            language=language,
            diarize=diarize,
            transcript_acc=full_transcript,
            caption_writer=caption_writer,
            caption_format=caption_format,
            save_to=save_to,
            v2_state=v2_state,
        )

    def _stream_stdin(
        self,
        client: DeepgramClient,
        *,
        model: str,
        language: str,
        api_version: int,
        diarize: bool,
        smart_format: bool,
        punctuate: bool,
        interim: bool,
        redact: tuple[str, ...],
        numerals: bool,
        encoding: str | None,
        sample_rate: int,
        channels: int,
        save_to: str | None,
        caption_format: str | None,
    ) -> BaseResult | ListenCodedError:
        import asyncio

        self._echo = not _machine_format()
        resolved_encoding = encoding or "linear16"
        if not encoding:
            print_warning(
                "No --encoding specified — assuming linear16. "
                "Pass --encoding to suppress this warning.",
                stderr=True,
                ignore_quiet=True,
            )

        caption_writer: StreamingCaptionWriter | None = None

        if caption_format:
            caption_writer = StreamingCaptionWriter(caption_format, echo=self._echo)
            note = f"Model: {model} · Language: {language}"
            if diarize:
                note += " · Speaker labels enabled"
            note += f" · {_finish_keys()} to finish"
            try:
                caption_writer.print_header(
                    note=note if caption_format == "webvtt" else None
                )
            except OSError as exc:
                if not reader_gone(exc, sys.stdout):
                    raise
                # As for the microphone: no stdin read, no socket opened.
                return self._output_closed_early(
                    "stdin", model, language, diarize, caption_writer, caption_format
                )
        else:
            status.print(
                f"[green]✓[/green] Streaming stdin · {model} · press "
                f"{_finish_keys()} to finish"
            )

        _freeze_at_exit()
        return asyncio.run(
            self._ws_stdin(
                client,
                model=model,
                language=language,
                api_version=api_version,
                diarize=diarize,
                smart_format=smart_format,
                punctuate=punctuate,
                interim=interim,
                redact=redact,
                numerals=numerals,
                encoding=resolved_encoding,
                sample_rate=sample_rate,
                channels=channels,
                caption_writer=caption_writer,
                caption_format=caption_format,
                save_to=save_to,
            )
        )

    async def _ws_stdin(
        self,
        client: DeepgramClient,
        *,
        model: str,
        language: str,
        api_version: int,
        diarize: bool,
        smart_format: bool,
        punctuate: bool,
        interim: bool,
        redact: tuple[str, ...],
        numerals: bool,
        encoding: str,
        sample_rate: int,
        channels: int,
        caption_writer: StreamingCaptionWriter | None = None,
        caption_format: str | None = None,
        save_to: str | None = None,
    ) -> BaseResult | ListenCodedError:
        import asyncio

        from . import live

        url = self._ws_url(
            client,
            api_version=api_version,
            model=model,
            language=language,
            diarize=diarize,
            smart_format=smart_format,
            punctuate=punctuate,
            interim=interim,
            redact=redact,
            numerals=numerals,
            encoding=encoding,
            sample_rate=sample_rate,
            channels=channels,
        )
        self._ws_host = urlsplit(url).hostname or ""
        api_key = client.auth_manager.get_api_key()
        full_transcript: list[str] = []
        v2_state = self._new_v2_state() if api_version >= 2 else None

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=live.QUEUE_MAX)
        closing = threading.Event()
        reader = live.StdinReader(
            loop,
            queue,
            closing,
            read_size=live.frame_bytes(encoding, sample_rate, channels),
            fd=_stdin_fd(),
        )

        def on_message(raw: str | bytes) -> None:
            self._handle_ws_message(
                raw,
                full_transcript,
                diarize=diarize,
                interim=interim,
                caption_writer=caption_writer,
                v2_state=v2_state,
                requested_model=model,
            )

        outcome = await live.run_session(
            url,
            _socket_headers(api_key),
            on_message=on_message,
            queue=queue,
            closing=closing,
            start_source=reader.start,
            keepalive=api_version < 2,
            byte_rate=live.bytes_per_second(encoding, sample_rate, channels),
        )
        return self._finish_live(
            outcome,
            source="stdin",
            model=model,
            language=language,
            diarize=diarize,
            transcript_acc=full_transcript,
            caption_writer=caption_writer,
            caption_format=caption_format,
            save_to=save_to,
            v2_state=v2_state,
        )

    def _output_closed_early(
        self,
        source: str,
        model: str,
        language: str,
        diarize: bool,
        caption_writer: StreamingCaptionWriter,
        caption_format: str,
    ) -> BaseResult | ListenCodedError:
        """stdout closed before the session started: the quiet result of a
        session whose reader went away, without capturing or uploading."""
        from . import live

        live.silence_stdout()
        return self._finish_live(
            live.LiveOutcome(stdout_closed=True),
            source=source,
            model=model,
            language=language,
            diarize=diarize,
            transcript_acc=[],
            caption_writer=caption_writer,
            caption_format=caption_format,
            save_to=None,
            v2_state=None,
        )

    def _finish_live(
        self,
        outcome: live.LiveOutcome,
        *,
        source: str,
        model: str,
        language: str,
        diarize: bool,
        transcript_acc: list[str],
        caption_writer: StreamingCaptionWriter | None,
        caption_format: str | None,
        save_to: str | None,
        v2_state: dict[str, Any] | None,
    ) -> BaseResult | ListenCodedError:
        """Turn a session outcome into the command result, after the socket
        is closed: flush Flux turns, report, and run ``--save-to``."""
        from . import live

        # Flux may close mid-turn without an EndOfTurn; emit what we have.
        if v2_state is not None:
            try:
                self._flush_v2(v2_state, transcript_acc, caption_writer=caption_writer)
            except OSError as exc:
                gone = reader_gone(exc, sys.stdout)
                live.silence_stdout()
                if not gone and outcome.status == "success":
                    outcome = live.output_failed(exc)

        if outcome.status == "cancelled":
            status.print("\n[yellow]Stopped.[/yellow]")
            if outcome.incomplete:
                print_warning(msg.W_LISTEN_STOP_INCOMPLETE, stderr=True)
            if outcome.signal == getattr(signal, "SIGTERM", None):
                # Drained like Ctrl-C; the process then ends by SIGTERM
                # (exit_code_for), so supervisors see the status they sent.
                self._reraise_signal = outcome.signal

        transcript = " ".join(transcript_acc)
        saved_to: str | None = None
        if save_to:
            if caption_writer and caption_writer.accumulated_words:
                content = captions_from_words(
                    caption_writer.accumulated_words, caption_format or "webvtt"
                )
            else:
                content = transcript
            if content:
                self._save_transcript(content, save_to)
                saved_to = save_to
                status.print(f"[green]✓[/green] Saved to {save_to}")

        def kept() -> dict[str, Any]:
            # The finals received so far travel with a failure.
            out: dict[str, Any] = {
                "transcript": transcript,
                "transcript_chars": len(transcript),
            }
            if saved_to:
                out["saved_to"] = saved_to
            return out

        self._live_kept = kept()
        if outcome.status == "drain_timeout":
            limit = round(outcome.drain_limit_s, 3)
            template = (
                msg.E_DRAIN_CAP
                if outcome.drain_reason == "cap"
                else msg.E_DRAIN_TIMEOUT
            )
            text = template.format(limit_s=f"{limit:g}")
            return self._coded_failure(
                text,
                code=msg.CODE_STREAM_DRAIN_TIMEOUT,
                hint_human=msg.H_DRAIN_TIMEOUT,
                hint_agent=msg.H_DRAIN_TIMEOUT,
                details={
                    "reason": outcome.drain_reason or "idle",
                    "limit_s": limit,
                    **kept(),
                },
            )
        if outcome.status == "error" and outcome.kind == "server":
            server: dict[str, Any] = {}
            if outcome.close_code is not None:
                server["close_code"] = outcome.close_code
            if outcome.request_id:
                server["request_id"] = outcome.request_id
            return self._coded_failure(
                outcome.error or "",
                code=msg.CODE_SERVER_ERROR,
                hint_human=msg.H_SERVER,
                hint_agent=msg.A_SERVER,
                details={**server, **kept()},
            )
        if outcome.status == "error" and outcome.kind == "network":
            return self._coded_failure(
                outcome.error or msg.E_LISTEN_CONNECTION_LOST,
                code=msg.CODE_NETWORK_UNAVAILABLE,
                hint_human=msg.H_NETWORK,
                hint_agent=msg.A_NETWORK.format(prog=_prog()),
                details={
                    "host": self._ws_host,
                    "reason": "connection lost",
                    **kept(),
                },
            )

        if outcome.status == "error" and outcome.kind == "output":
            return self._output_unwritable(outcome.os_error or "", kept())
        if outcome.status == "error" and outcome.kind == "read":
            # Reading stdin failed (EISDIR, EBADF, EIO on a hang-up). The
            # fix is the same as for a missing source: pass a file or URL.
            return self._coded_failure(
                outcome.error or "",
                code=msg.CODE_INVALID_ARGUMENT,
                hint_human=msg.H_LISTEN_STDIN_UNREADABLE,
                hint_agent=msg.A_LISTEN_STDIN_UNREADABLE,
                details=kept(),
                next_step=f"{_prog()} {self.name} --help",
            )

        if outcome.status == "error":
            # An error of no known kind: report it without a stdin hint.
            return self._coded_failure(
                outcome.error or msg.E_LISTEN_CONNECTION_LOST,
                code=msg.CODE_NETWORK_UNAVAILABLE,
                hint_human=msg.H_NETWORK,
                hint_agent=msg.A_NETWORK.format(prog=_prog()),
                details={"host": self._ws_host, "reason": "connection lost", **kept()},
            )

        result = ListenResult(
            status="success",
            source=source,
            mode="live",
            model=model,
            served_model=(v2_state or {}).get("served_model"),
            language=language,
            diarized=diarize,
            transcript=transcript,
            caption_format=caption_writer.fmt if caption_writer else None,
        )
        if outcome.status == "cancelled" and not (
            source == "mic" and outcome.signal == signal.SIGINT
        ):
            # Ctrl-C is how a mic session normally ends: the transcript so
            # far is the result, exit 0. Other sources, and SIGTERM for
            # every source, stay "cancelled". Ctrl-Break on Windows is a
            # hard stop like SIGTERM, so it stays "cancelled" on mic too.
            result.status = "cancelled"
        return result

    def _coded_failure(
        self,
        text: str,
        *,
        code: str,
        hint_human: str,
        hint_agent: str,
        details: dict[str, Any],
        next_step: str | None = None,
    ) -> ListenCodedError:
        """Report a live-stream failure on stderr and return its envelope."""
        hint = hint_agent if (_agentic or agent_mode()) else hint_human
        print_error(escape(text))
        print_hint(escape(hint))
        return ListenCodedError(
            error=text, code=code, hint=hint, next_step=next_step, details=details
        )

    def _output_unwritable(
        self, os_error: str, kept: dict[str, Any]
    ) -> ListenCodedError:
        """stdout couldn't be written: fd 1 is already silenced,
        so the envelope goes to stderr only, as its two lines."""
        return self._coded_failure(
            msg.E_OUTPUT_UNWRITABLE.format(output="stdout", reason=os_error),
            code=msg.CODE_OUTPUT_UNWRITABLE,
            hint_human=msg.H_OUTPUT_UNWRITABLE,
            hint_agent=msg.A_OUTPUT_UNWRITABLE.format(prog=_prog(), reason=os_error),
            details={"path": "-", "reason": os_error, **kept},
        )

    def exit_code_for(self, result: Any) -> int:
        """A SIGTERM-drained stream ends by SIGTERM itself: the
        result is already written, so flush and re-raise it here. A final
        result that couldn't be written to stdout exits 1."""
        if self._reraise_signal is not None:
            signum, self._reraise_signal = self._reraise_signal, None
            from . import live

            live.die_by_signal(signum)
        if self._output_failed:
            return 1
        return super().exit_code_for(result)

    # ── Shared WebSocket helpers ───────────────────────────────────────

    def _ws_url(
        self,
        client: DeepgramClient,
        *,
        api_version: int,
        model: str,
        language: str,
        diarize: bool,
        smart_format: bool,
        punctuate: bool,
        interim: bool,
        encoding: str,
        sample_rate: int,
        channels: int,
        redact: tuple[str, ...] = (),
        numerals: bool = False,
    ) -> str:
        # v1 and v2 (Flux) have different query-param vocabularies. The v2
        # endpoint rejects v1-only params (language, smart_format, punctuate,
        # channels, diarize, interim_results) with HTTP 400, so build the
        # param set per version rather than sending the v1 shape to both.
        params: dict[str, Any] = {
            "model": model,
            "encoding": encoding,
            "sample_rate": sample_rate,
        }
        if api_version >= 2:
            # Flux (listen v2): turn-based, no interim/diarize/smart_format;
            # language is encoded in the model name (e.g. flux-general-en).
            pass
        else:
            params["language"] = language
            params["smart_format"] = "true" if smart_format else "false"
            params["punctuate"] = "true" if punctuate else "false"
            params["channels"] = channels
            if diarize:
                params["diarize"] = "true"
            if interim:
                params["interim_results"] = "true"
        # redact / numerals are valid on both versions. redact is repeatable;
        # doseq=True expands a sequence into redact=pci&redact=numbers (and
        # leaves a bare string as a single scalar param).
        if redact:
            params["redact"] = redact
        if numerals:
            params["numerals"] = "true"
        base = _ws_base(client)
        return f"{base}/v{api_version}/listen?{urlencode(params, doseq=True)}"

    def _handle_ws_message(
        self,
        raw_msg: str | bytes,
        transcript_acc: list[str],
        *,
        diarize: bool,
        interim: bool,
        caption_writer: StreamingCaptionWriter | None = None,
        v2_state: dict[str, Any] | None = None,
        requested_model: str = "",
    ) -> None:
        """Parse one WebSocket message and print/accumulate the transcript.

        Handles both v1 (`Results`) and Flux/v2 (`TurnInfo`) message shapes,
        and reads the served model from Flux's ``Connected`` frame; other
        control frames (Metadata, …) are ignored. Flux turns are stateful, so
        v2 callers must pass a ``v2_state`` dict (see ``_new_v2_state``) and
        call ``_flush_v2`` once the stream closes. ``requested_model`` is the
        ``--model`` value, compared with the one the server reports.
        """
        try:
            data = json.loads(raw_msg)
        except Exception:
            return

        msg_type = data.get("type")
        if msg_type == "TurnInfo":
            if v2_state is not None:
                self._handle_v2_turn(
                    data,
                    transcript_acc,
                    v2_state,
                    interim=interim,
                    caption_writer=caption_writer,
                )
            return

        if msg_type == "Connected":
            if v2_state is not None:
                self._handle_v2_connected(data, v2_state, requested_model)
            return

        # Flux STT (v2) fatal errors arrive as a control frame (type "Error").
        # Raising propagates the failure through the stream and Click exit status.
        if msg_type == "Error" and v2_state is not None:
            code = data.get("code") or "UNKNOWN_ERROR"
            description = data.get("description") or "No description provided"
            raise click.ClickException(
                msg.E_LISTEN_FLUX_ERROR.format(flux_code=code, description=description)
            )

        if msg_type != "Results":
            return

        channel = data.get("channel", {})
        alternatives = channel.get("alternatives", [])
        if not alternatives:
            return

        alt = alternatives[0]
        is_final = data.get("is_final", False)

        if is_final:
            words = alt.get("words", [])

            # Caption mode: route words to the writer, suppress plain text output
            if caption_writer and words:
                start = words[0].get("start", data.get("start", 0.0))
                end = words[-1].get("end", start + data.get("duration", 0.0))
                caption_writer.write_entry(words, start, end)
                transcript_acc.append(alt.get("transcript", ""))
                return

            # Diarize mode: format with speaker labels
            if diarize and words:
                line = format_diarized_words(words)
                if line:
                    transcript_acc.append(line)
                    self._print_final(line)
                    return

            transcript = alt.get("transcript", "")
            if transcript:
                transcript_acc.append(transcript)
                self._print_final(transcript)

        elif interim and not caption_writer:
            transcript = alt.get("transcript", "")
            if transcript:
                self._print_interim(transcript)

    def _print_final(self, line: str) -> None:
        """A final transcript line: stdout, or under a machine format only
        ``INFO:`` on stderr with ``--verbose`` (the result is the payload)."""
        if self._echo:
            print(line, flush=True)
        else:
            if self._verbose:
                try:
                    print_info(escape(line), stderr=True)
                except OSError:
                    # A failing stderr is not a failing stdout: keep
                    # streaming, and keep the result that is the payload.
                    pass

    def _print_interim(self, text: str) -> None:
        """An interim rewrite; dropped under a machine format."""
        if self._echo:
            print(f"\r{text}          ", end="", flush=True)

    @staticmethod
    def _new_v2_state() -> dict[str, Any]:
        """Per-stream state for Flux (v2): turn tracking (see
        ``_handle_v2_turn``) and the model the server said served the stream."""
        return {"turns": {}, "order": [], "served_model": None}

    def _handle_v2_connected(
        self,
        data: dict[str, Any],
        v2_state: dict[str, Any],
        requested_model: str,
    ) -> None:
        """Record the model a Flux ``Connected`` frame names, and say so on
        stderr when it isn't the name that was asked for.

        A model name with no version, such as ``flux-general-en``, resolves
        to the current default version, and which version that is changes
        over time. ``model_info`` is optional: when the
        server leaves it out, nothing is recorded and nothing is printed.
        """
        served = _served_model(data.get("model_info"))
        if served is None or v2_state.get("served_model") is not None:
            return
        v2_state["served_model"] = served
        if requested_model and served != requested_model:
            try:
                print_info(
                    msg.N_LISTEN_SERVED_MODEL.format(
                        served=escape(served), requested=escape(requested_model)
                    ),
                    stderr=True,
                )
            except OSError:
                # As for a transcript line under a machine format: a failing
                # stderr doesn't end the stream.
                pass

    def _handle_v2_turn(
        self,
        data: dict[str, Any],
        transcript_acc: list[str],
        v2_state: dict[str, Any],
        *,
        interim: bool,
        caption_writer: StreamingCaptionWriter | None = None,
    ) -> None:
        """Render a Flux (listen v2) ``TurnInfo`` message.

        Flux is turn-based: a turn's transcript grows across ``Update`` /
        ``StartOfTurn`` events and is finalized by ``EndOfTurn`` (the analogue
        of v1's ``is_final``). But a finite file/stdin stream often ends
        mid-turn, so the final turn may never get an ``EndOfTurn`` — we keep
        the latest transcript per turn and ``_flush_v2`` emits any turn left
        unfinalized when the socket closes. Diarization is not a v2 feature,
        so there are no speaker labels here.
        """
        turn_index = data.get("turn_index", 0)
        transcript = data.get("transcript", "")
        event = data.get("event")

        turns = v2_state["turns"]
        st = turns.get(turn_index)
        if st is None:
            st = {
                "transcript": "",
                "words": [],
                "final": False,
                "start": 0.0,
                "end": 0.0,
            }
            turns[turn_index] = st
            v2_state["order"].append(turn_index)

        # Keep the most complete transcript seen for this turn, plus the turn's
        # audio window — the only timing Flux guarantees. Per-word start/end are
        # optional on TurnInfo and usually absent, so captions key off the window.
        if transcript:
            st["transcript"] = transcript
            st["words"] = data.get("words", [])
            st["start"] = data.get("audio_window_start", st["start"])
            st["end"] = data.get("audio_window_end", st["end"])

        if event == "EndOfTurn":
            self._emit_v2_turn(st, transcript_acc, caption_writer=caption_writer)
        elif event == "Update" and interim and not caption_writer and transcript:
            self._print_interim(transcript)

    def _emit_v2_turn(
        self,
        st: dict[str, Any],
        transcript_acc: list[str],
        *,
        caption_writer: StreamingCaptionWriter | None,
    ) -> None:
        """Finalize one Flux turn: print it (or route words to captions) once."""
        if st["final"]:
            return
        st["final"] = True
        transcript = st["transcript"]
        if not transcript:
            return
        if caption_writer:
            start, end = st["start"], st["end"]
            words = self._timed_v2_words(st["words"], transcript, start, end)
            caption_writer.write_entry(words, start, end)
            transcript_acc.append(transcript)
        else:
            transcript_acc.append(transcript)
            self._print_final(transcript)

    @staticmethod
    def _timed_v2_words(
        words: list[dict[str, Any]],
        transcript: str,
        start: float,
        end: float,
    ) -> list[dict[str, Any]]:
        """Give Flux turn words the start/end the caption converter requires.

        ``captions_from_words`` raises ``KeyError: 'start'`` on words without
        timings, and Flux ``TurnInfo`` words carry only ``{word, confidence}``.
        Spread the turn's audio window evenly across the words (keeping any real
        per-word timings Flux does send), and synthesise a single word from the
        transcript if the turn arrived without a word list at all.
        """
        if not words:
            return [{"word": transcript, "start": start, "end": end}]
        if all(w.get("start") is not None and w.get("end") is not None for w in words):
            return words
        n = len(words)
        span = max(0.0, end - start)
        step = span / n if n else 0.0
        timed: list[dict[str, Any]] = []
        for i, w in enumerate(words):
            tw = dict(w)
            if tw.get("start") is None:
                tw["start"] = start + i * step
            if tw.get("end") is None:
                tw["end"] = start + (i + 1) * step
            timed.append(tw)
        return timed

    def _flush_v2(
        self,
        v2_state: dict[str, Any],
        transcript_acc: list[str],
        *,
        caption_writer: StreamingCaptionWriter | None = None,
    ) -> None:
        """Emit any Flux turns the stream closed without an ``EndOfTurn``."""
        for turn_index in v2_state["order"]:
            self._emit_v2_turn(
                v2_state["turns"][turn_index],
                transcript_acc,
                caption_writer=caption_writer,
            )

    # ── Output rendering ───────────────────────────────────────────────

    def output_result(self, result: Any, config: Config) -> None:
        """Render the result. Streaming results are already printed line-by-line."""
        import json as _json
        from datetime import date, datetime

        def _default(obj: Any) -> str:
            if isinstance(obj, (datetime, date)):
                return obj.isoformat()
            return str(obj)

        fmt = get_output_format()

        # Live: transcript lines (or captions) were printed as they arrived.
        # Under a machine format nothing was, and the final result, whatever
        # its status, is the one payload on stdout.
        if isinstance(result, ListenResult) and result.mode == "live":
            if fmt not in ("json", "yaml"):
                return
            engine = _live_engine()
            payload = result.model_dump(exclude_none=True)
            try:
                if fmt == "json":
                    sys.stdout.write(
                        _json.dumps(
                            payload, indent=2, ensure_ascii=False, default=_default
                        )
                        + "\n"
                    )
                    sys.stdout.flush()
                else:
                    import yaml

                    sys.stdout.write(
                        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
                    )
                    sys.stdout.flush()
            except OSError as exc:
                gone = reader_gone(exc, sys.stdout)
                engine.silence_stdout()
                if gone:
                    # The reader went away (`| true`): end quietly, exit as is.
                    return
                # stdout can't take the result (ENOSPC, EIO): output_unwritable
                # on stderr, exit 1.
                reason = engine.output_failed(exc).os_error or ""
                kept = self._live_kept or {
                    "transcript": result.transcript,
                    "transcript_chars": len(result.transcript),
                }
                self._output_unwritable(reason, kept)
                self._output_failed = True
            return

        if not isinstance(result, ListenResult) or result.status != "success":
            if fmt == "text":
                # Not a machine format: errors are on stderr, as by default.
                return
            try:
                super().output_result(result, config)
            except OSError:
                # Already reported on stderr; keep the exit flush from
                # failing again on a full or broken stdout.
                _live_engine().silence_stdout()
            return

        # Caption mode: print captions to stdout regardless of output format
        if result.captions is not None:
            print(result.captions)
            return

        # Pre-recorded: full structured output
        if fmt in ("json", "yaml", "text"):
            if fmt == "json" and self._may_compact():
                full = (
                    result._body + b"\n"
                    if result._body is not None
                    else (
                        _json.dumps(
                            result.full_result or result.model_dump(exclude_none=True),
                            indent=2,
                            ensure_ascii=False,
                            default=_default,
                        )
                        + "\n"
                    ).encode()
                )
                if len(full) > COMPACT_THRESHOLD:
                    self._write_stdout(self._compact(result, full))
                    return
            if fmt == "json" and result._body is not None:
                data = result._body
                if _stdout_is_tty():
                    # A person reading a terminal: indented and highlighted.
                    out.print_json(data.decode("utf-8", "replace"))
                    return
            elif fmt == "text":
                text = result.transcript.strip()
                data = (text + "\n").encode() if text else b""
            else:
                payload = (
                    result.full_result
                    if result.full_result
                    else result.model_dump(exclude_none=True)
                )
                if fmt == "yaml":
                    data = _yaml_text(payload).encode()
                elif _stdout_is_tty():
                    out.print_json(_json.dumps(payload, indent=2, default=_default))
                    return
                else:
                    data = _json.dumps(
                        payload, indent=2, ensure_ascii=False, default=_default
                    ).encode()
            self._write_stdout(data + b"\n" if fmt == "json" else data)
            return

        # Table / default: metadata + transcript
        self._print_prerecorded_result(result)

    def _may_compact(self) -> bool:
        """Compaction's conditions other than size: agent mode (a hard AI
        agent signal, or DG_AGENT=1), a format chosen by detection rather
        than asked for, no --full-output, and stdout neither a regular file
        nor the null device."""
        from deepctl_core.result_store import stdout_is_file_or_null

        return (
            get_output_format() == "json"
            and format_source() not in ("explicit", "default")
            and agent_mode()
            and not self._full_output
            and not stdout_is_file_or_null()
        )

    def _compact(self, result: ListenResult, full: bytes) -> bytes:
        """Save ``full`` and the transcript to files and return the
        summary for stdout, or, when no directory takes them, the
        ``state_unwritable`` envelope (and the run exits 1)."""
        from deepctl_core import result_store
        from deepctl_core.login_state import state_dir
        from deepctl_core.messages import display_path

        text = result.transcript.strip()
        text_bytes = (text + "\n").encode() if text else b""
        size = _human_bytes(len(full))
        prog = _prog()

        def refused(path: str) -> None:
            print_warning(
                msg.W_COMPACT_TEMP_REFUSED.format(path=escape(path)),
                stderr=True,
                ignore_quiet=True,
            )

        state = state_dir()
        try:
            saved = result_store.save(full, text_bytes, state=state, warn=refused)
        except result_store.ResultStoreError:
            failure = self._coded_failure(
                msg.E_COMPACT_UNWRITABLE.format(
                    full_result_bytes_human=size,
                    prog=prog,
                    dir=display_path(state),
                ),
                code=msg.CODE_STATE_UNWRITABLE,
                hint_human=msg.H_COMPACT_UNWRITABLE,
                hint_agent=msg.A_COMPACT_UNWRITABLE,
                details={"dir": str(state)},
            )
            self._output_failed = True
            return (
                json.dumps(failure.model_dump(), indent=2, ensure_ascii=False) + "\n"
            ).encode()

        sys.stderr.write(
            "INFO: "
            + msg.N_COMPACT.format(
                full_result_bytes_human=size,
                full_result_path=saved.full_result_path,
            )
            + "\n"
        )
        sys.stderr.flush()
        metadata = (result.full_result or {}).get("metadata") or {}
        compact: dict[str, Any] = {
            "schema_version": 1,
            "status": "success",
            "truncated": True,
            "full_result_path": str(saved.full_result_path),
            "full_result_bytes": len(full),
            "transcript_path": str(saved.transcript_path),
            "transcript_chars": len(text),
            "transcript_preview": text.encode()[:COMPACT_PREVIEW_BYTES].decode(
                "utf-8", "ignore"
            ),
        }
        if isinstance(metadata.get("request_id"), str):
            compact["request_id"] = metadata["request_id"]
        duration = metadata.get("duration")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            compact["duration_s"] = duration
        compact["hint"] = msg.A_COMPACT
        compact["next_step"] = None
        return (json.dumps(compact, indent=2, ensure_ascii=False) + "\n").encode()

    def _write_stdout(self, data: bytes) -> None:
        """Write the prerecorded payload to stdout in one write.

        A reader that went away ends the run quietly; any other write
        failure (ENOSPC, EIO) is ``output_unwritable``, exit 1.
        """
        if not data:
            return
        try:
            sys.stdout.flush()
            stream = getattr(sys.stdout, "buffer", None)
            if stream is None:
                sys.stdout.write(data.decode("utf-8", "replace"))
            else:
                stream.write(data)
            sys.stdout.flush()
        except OSError as exc:
            gone = reader_gone(exc, sys.stdout)
            _silence_stdout()
            if gone:
                return
            reason = " ".join(str(exc.strerror or exc).split())[:200]
            self._output_unwritable(reason or exc.__class__.__name__, {})
            self._output_failed = True

    def _print_prerecorded_result(self, result: ListenResult) -> None:
        """Print metadata table followed by transcript (and optionally summary/topics)."""
        metadata = (result.full_result or {}).get("metadata", {})
        model_info = metadata.get("model_info", {})
        model_name: str | None = None
        model_version: str | None = None
        for info in model_info.values():
            model_name = info.get("name")
            model_version = info.get("version")
            break

        table = Table(show_header=False, box=None, padding=(0, 2))
        table.add_column("Key", style="dim")
        table.add_column("Value")

        source_shown = result.source_path
        if result.source == "url":
            from deepctl_shared_utils.validation import display_url

            source_shown = display_url(source_shown)
        table.add_row("Source", source_shown)
        table.add_row("Model", model_name or result.model)
        if model_version:
            table.add_row("Version", model_version)
        if result.duration_seconds:
            m, s = divmod(result.duration_seconds, 60)
            table.add_row("Duration", f"{int(m)}:{s:05.2f}")
        channels_count = metadata.get("channels")
        if channels_count is not None:
            table.add_row("Channels", str(int(channels_count)))
        if result.diarized:
            table.add_row("Diarization", "enabled")
        if result.saved_to:
            table.add_row("Saved to", result.saved_to)

        out.print(table)
        out.print()

        # Transcript — use plain print() so [Speaker N] labels are never
        # interpreted as Rich markup and output always reaches the terminal.
        if result.transcript:
            print(result.transcript.strip())
        else:
            print("(no transcript in response)")

        # Summary (if present in full_result)
        if result.full_result:
            summary = extract_summary(result.full_result)
            if summary:
                out.print()
                out.print("[green]Summary:[/green]")
                print(f"  {summary}")

            topics_list = extract_topics(result.full_result)
            if topics_list:
                out.print()
                out.print("[green]Topics:[/green]")
                for t in topics_list:
                    out.print(f"  • {t}")

            sentiment = extract_sentiment(result.full_result)
            if sentiment:
                out.print()
                out.print("[green]Sentiment:[/green]")
                print(f"  {sentiment}")

    # ── Utilities ──────────────────────────────────────────────────────

    def _print_probe_table(self, probe_result: Any) -> None:
        from deepctl_shared_utils.ffprobe_models import AudioProbeResult

        if not isinstance(probe_result, AudioProbeResult):
            return

        table = Table(title="Audio Analysis", show_header=False, padding=(0, 2))
        table.add_column("Property", style="cyan")
        table.add_column("Value")

        if probe_result.format:
            fmt = probe_result.format
            if fmt.format_name:
                table.add_row("Format", fmt.format_name)
            if fmt.duration is not None:
                m, s = divmod(fmt.duration, 60)
                table.add_row("Duration", f"{int(m)}:{s:05.2f}")
            if fmt.size is not None:
                table.add_row("Size", f"{fmt.size / 1_048_576:.2f} MB")
            if fmt.bit_rate:
                table.add_row("Bit Rate", f"{int(fmt.bit_rate) // 1000} kbps")

        if probe_result.streams:
            stream = probe_result.streams[0]
            if stream.codec_name:
                label = stream.codec_name
                if stream.codec_long_name:
                    label = f"{stream.codec_name} ({stream.codec_long_name})"
                table.add_row("Codec", label)
            if stream.sample_rate:
                table.add_row("Sample Rate", f"{stream.sample_rate} Hz")
            if stream.channels is not None:
                layout = f" ({stream.channel_layout})" if stream.channel_layout else ""
                table.add_row("Channels", f"{stream.channels}{layout}")
            if stream.bits_per_sample:
                table.add_row("Bit Depth", f"{stream.bits_per_sample}-bit")

        status.print(table)
        status.print()

    def _save_transcript(self, transcript: str, file_path: str) -> None:
        path = Path(file_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(transcript, encoding="utf-8")
