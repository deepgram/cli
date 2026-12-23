"""Base command class for deepctl commands."""

import sys
from abc import ABC, abstractmethod
from typing import Any, ClassVar, TextIO

import click

from . import credentials
from .auth import AuthManager
from .client import DeepgramClient
from .config import Config, flush_config_notices
from .hosts import CredentialHostError
from .models import CodedErrorResult, ErrorResult
from .output import (
    _agentic,
    _output_config,
    print_error,
    print_error_hint,
    print_hint,
    stderr_console,
)
from .output import console as stdout_console
from .timing import TimingContext
from .transport import TransportError

# The PAYLOAD console -- stdout, deliberately. Tables, JSON and raw text
# written by _output_* are the machine-readable result and belong there.
# Shared instance rather than a bare Console() so it honours the agentic
# no-color/highlight settings; diagnostics use stderr_console instead.
console = stdout_console


# Mode A stderr grammar: every line starts with one of
# these. Lines that start with "Error"/"Warning" are 0.4.0 error text a
# command printed itself, kept until a later release codes them.
_MODE_A_PREFIXES = (
    "ERROR: ",
    "WARN: ",
    "INFO: ",
    "HINT: ",
    "OK: ",
    "DEPRECATED: ",
    "Error",
    "Warning",
)

# Built-in commands whose requests go through DeepgramClient and the shared
# Transport. In mode A their handlers run without status chrome on
# stderr. Other commands print things the caller needs there (login's device
# code, dg api's response errors, debug-probe's proxy address), so they keep
# it. Built-in names can't be taken by plugins.
_CHROME_FREE_COMMANDS = frozenset(
    {
        "billing",
        "keys",
        "listen",
        "members",
        "models",
        "projects",
        "read",
        "requests",
        "speak",
        "transcribe",
        "usage",
    }
)


class _ModeAStderr:
    """``sys.stderr`` for a command's handler in mode A: drops status chrome.

    Each write that starts a line is kept or dropped as a whole, so one
    ``print`` that wraps over several lines stays together.
    """

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._keep = True
        self._line_start = True

    def write(self, text: str) -> int:
        if not text:
            return 0
        if self._line_start:
            first = text.lstrip("\n").split("\n", 1)[0]
            self._keep = bool(first.strip()) and first.startswith(_MODE_A_PREFIXES)
        if self._keep:
            self._stream.write(text)
        self._line_start = text.endswith("\n")
        return len(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class UnexpectedCommandError(click.ClickException):
    """A command failed with an error it didn't raise on purpose.

    BaseCommand raises this `from` the original error. Telemetry reports
    only that cause; every other ClickException is a message to the user.
    """


class BaseCommand(ABC):
    """Base class for all deepctl commands."""

    # Command metadata (to be overridden by subclasses)
    name: str = ""
    help: str = ""
    short_help: str | None = None
    hidden: bool = False  # set True to hide from dg --help (e.g. deprecated aliases)
    # Output formats this command takes after its name, beyond the root
    # -o's json, yaml, table and csv (``dg listen -o text``).
    extra_output_formats: tuple[str, ...] = ()

    # Command requirements
    requires_auth: bool = False
    requires_project: bool = False
    ci_friendly: bool = True
    # True when stdout is a protocol channel (``dg mcp``): structured errors
    # then go to stderr only.
    stdout_is_protocol: bool = False

    # Result status -> process exit code, per the contract published in
    # llms-full.txt: 0 = success, 1 = error, 2 = user interrupt. A command that
    # reports failure must not exit 0 -- scripts and CI branch on the exit code,
    # not on the "status" field inside the payload. "cancelled" is 2 rather than
    # the shell's 130 to match that contract and main.py's own KeyboardInterrupt
    # handler; `dg mcp` in particular returns cancelled straight out of its
    # KeyboardInterrupt path. Any status not listed here exits 0
    # (success, succeeded, info, dry_run, warning).
    EXIT_CODES: ClassVar[dict[str, int]] = {
        "error": 1,
        "cancelled": 2,
    }

    # Agent-oriented metadata
    examples: ClassVar[list[str]] = []
    agent_help: str = ""

    def __init__(self) -> None:
        """Initialize base command."""
        if not self.name:
            raise ValueError("Command must have a name")
        if not self.help:
            raise ValueError("Command must have help text")
        self._guided: bool = True

    def execute(self, ctx: click.Context, **kwargs: Any) -> None:
        """Execute the command with Click context.

        Args:
            ctx: Click context
            **kwargs: Command arguments and options
        """
        with TimingContext(f"command_{self.name}_total"):
            # Output mode is set up by now; print queued config notices.
            flush_config_notices()
            credentials.flush_warnings()
            with TimingContext("command_setup"):
                # Get configuration from context
                config = ctx.obj.get("config")
                if not config:
                    config = Config()

                # Extract explicit credentials from kwargs if provided
                # (or from the global --api-key option stored on ctx.obj)
                explicit_api_key = kwargs.get("api_key") or (
                    ctx.obj.get("api_key") if ctx.obj else None
                )
                explicit_project_id = kwargs.get("project_id")

                # Create auth manager with explicit credentials
                auth_manager = AuthManager(
                    config, explicit_api_key, explicit_project_id
                )

                # Create Deepgram client
                client = self._make_client(config, auth_manager)

            # Refusals that need no credentials come before the auth check,
            # so a refused command sends nothing at all.
            early = self.pre_auth_check(config, **kwargs)
            if early is not None:
                try:
                    self.output_result(early, config)
                except (OSError, ValueError):
                    pass
                raise SystemExit(self.exit_code_for(early) or 1)

            # Check authentication if required
            if self.requires_auth:
                with TimingContext("authentication_check"):
                    try:
                        auth_manager.guard()
                        self._print_credential_source(config, auth_manager)
                    except TransportError as e:
                        # auth_required: the coded result on stdout and two
                        # stderr lines, like any other coded error.
                        self._report_transport_error(e, ctx, config, auth_manager)
                        raise SystemExit(1) from None
                    except Exception as auth_error:
                        # guard() already wrote the human-readable diagnosis to
                        # stderr, so don't duplicate it -- but stdout must still
                        # carry a parseable payload in a machine-readable
                        # format. A CI step doing `dg -o json ... > out.json`
                        # and parsing the result should get a structured error,
                        # not an empty file. output_result is a no-op in
                        # default mode, so this adds nothing for humans.
                        try:
                            self._output_error(auth_error, config)
                        except OSError:
                            # Downstream stream closed. BrokenPipeError is an
                            # OSError, so one clause covers both.
                            pass
                        except ValueError as exc:
                            # Rich raises ValueError("I/O operation on closed
                            # file") when the stream went away mid-write; any
                            # other ValueError is a real bug.
                            if "closed file" not in str(exc):
                                raise
                        raise SystemExit(1) from auth_error

            # Check project ID if required
            if self.requires_project:
                with TimingContext("project_validation"):
                    project_id = auth_manager.get_project_id()
                    if not project_id:
                        self._report_missing_project(config)
                        raise SystemExit(1)

            self._guided = self.is_guided(ctx)
            self._record_telemetry_context(ctx)

            # Execute the command
            try:
                with TimingContext(f"command_{self.name}_handler"):
                    result = self._run_handler(config, auth_manager, client, **kwargs)

                # Handle command result
                if result is not None:
                    with TimingContext("output_processing"):
                        try:
                            self.output_result(result, config)
                        except OSError:
                            # Downstream stream closed (e.g. an MCP host disconnected
                            # stdio after `dg mcp` finished). Nothing useful to log
                            # here because the logger writes to the same closed stream.
                            # BrokenPipeError is an OSError, so one clause covers both.
                            pass
                        except ValueError as exc:
                            if "closed file" not in str(exc):
                                raise

            except KeyboardInterrupt:
                stderr_console.print("\n[yellow]Command cancelled by user[/yellow]")
                raise click.Abort()

            except TransportError as e:
                self._report_transport_error(e, ctx, config, auth_manager)
                raise SystemExit(1) from None

            except CredentialHostError as e:
                # Already reported on stderr; nothing was sent.
                try:
                    self._output_error(e, config)
                except (OSError, ValueError):
                    pass
                raise SystemExit(1) from e

            except click.ClickException:
                # A message the command meant for the user; pass it through.
                raise

            except Exception as e:
                print_error(f"Command failed: {e}")
                print_error_hint(e)
                if config.get("output.verbose", False):
                    stderr_console.print_exception()
                raise UnexpectedCommandError(str(e)) from e

            # Payload is already on stdout; now make the exit code agree with it.
            exit_code = self.exit_code_for(result)
            if exit_code:
                raise SystemExit(exit_code)

    def _make_client(self, config: Config, auth_manager: AuthManager) -> Any:
        """The Deepgram client handed to ``handle``."""
        return DeepgramClient(config, auth_manager)

    def _print_credential_source(
        self, config: Config, auth_manager: AuthManager
    ) -> None:
        """Say where the credentials came from when no profile supplied them.

        Diagnostics, not the result: straight to stderr, so `-o json`
        output stays parseable (#104). The source is the resolver's, so a
        key from DEEPGRAM_API_KEY is reported as the environment's even
        though Config merges it into the profile.
        "No project ID specified" only for commands that need one.
        """
        if config.get("output.quiet", False):
            return
        source = auth_manager.get_credential_source()
        if source not in ("explicit flags", "environment variables"):
            return
        project_id = auth_manager.get_project_id()
        info = "INFO:" if _agentic else "[blue]ℹ[/blue]"
        stderr_console.print(f"{info} Using credentials from {source}")
        if project_id:
            from rich.markup import escape

            stderr_console.print(f"{info} Affecting project: {escape(project_id)}")
        elif self.requires_project:
            warn = "WARN:" if _agentic else "[yellow]⚠[/yellow]"
            stderr_console.print(f"{warn} No project ID specified")

    def _run_handler(
        self,
        config: Config,
        auth_manager: AuthManager,
        client: DeepgramClient,
        **kwargs: Any,
    ) -> Any:
        """Run ``handle``; in mode A, without status chrome on stderr."""
        if (
            not _output_config["agentic"]
            or _output_config["verbose"]
            or self.name not in _CHROME_FREE_COMMANDS
        ):
            return self.handle(config, auth_manager, client, **kwargs)
        real = sys.stderr
        sys.stderr = _ModeAStderr(real)
        try:
            return self.handle(config, auth_manager, client, **kwargs)
        finally:
            sys.stderr = real

    def _report_missing_project(self, config: Config) -> None:
        """Two stderr lines, and the coded result on stdout.

        The user has to set a project ID, so this isn't raised: the root
        handler would report it as a bug in dg.
        """
        from rich.markup import escape

        from . import messages as msg
        from .output import agent_mode
        from .transport import prog

        hint = msg.A_PROJECT_REQUIRED if agent_mode() else msg.H_PROJECT_REQUIRED
        hint = hint.format(prog=prog() or "dg")
        print_error(msg.E_PROJECT_REQUIRED)
        print_hint(escape(hint))
        try:
            self.output_result(
                CodedErrorResult(
                    error=msg.E_PROJECT_REQUIRED,
                    code=msg.CODE_PROJECT_REQUIRED,
                    hint=hint,
                ),
                config,
            )
        except (OSError, ValueError):
            pass

    def _report_transport_error(
        self,
        error: TransportError,
        ctx: click.Context,
        config: Config,
        auth_manager: AuthManager,
    ) -> None:
        """Two stderr lines, and the coded result on stdout."""
        from rich.markup import escape

        from . import transport

        command_path = " ".join(ctx.command_path.split()[1:])
        result = transport.render(
            error, command_path=command_path, auth_manager=auth_manager
        )
        print_error(escape(result.error))
        print_hint(escape(result.hint))
        if self.stdout_is_protocol:
            return
        try:
            self.output_result(result, config)
        except (OSError, ValueError):
            pass

    def pre_auth_check(self, config: Config, **kwargs: Any) -> Any | None:
        """Return a result to stop with before authentication, or ``None``.

        Override for refusals that must happen before any request,
        including the credential check.
        """
        return None

    def _output_error(self, error: Exception, config: Config) -> None:
        """Write the structured payload for an error that stops the command."""
        if isinstance(error, CredentialHostError):
            if self.stdout_is_protocol:
                return
            self.output_result(
                CodedErrorResult(error=error.error, code=error.code, hint=error.hint),
                config,
            )
        else:
            self.output_result(ErrorResult(error=str(error)), config)

    def exit_code_for(self, result: Any) -> int:
        """Map a command result to a process exit code.

        Args:
            result: Command result (may be None)

        Returns:
            Exit code for this result's status; 0 when it reported no failure
        """
        status = str(getattr(result, "status", "") or "")
        return self.EXIT_CODES.get(status, 0)

    def is_guided(self, ctx: click.Context) -> bool:
        """True only when the user invoked this command with no input at all.

        'No input' = no positional arg, no flag, no option value, no env-var
        override. The single rule for every command: any user-provided signal
        means scripting intent — skip prompts. Only the bare invocation gets
        the guided/interactive flow.

        Returns False whenever telemetry's `_agentic` heuristic fires
        (CI=1, --agent-friendly, --non-interactive, AI tool env vars, etc.).
        """
        if _agentic:
            return False
        for param in ctx.command.params:
            if not param.name:
                continue
            src = ctx.get_parameter_source(param.name)
            if src is not None and src.name in ("COMMANDLINE", "ENVIRONMENT"):
                return False
        return True

    def _record_telemetry_context(self, ctx: click.Context) -> None:
        """Record the command path and user-supplied flag names for telemetry.

        Stored in a stdlib dict that telemetry reads only if this run reports
        an error, so the success path never loads the telemetry SDK. Wrapped
        in a bare except so it can never crash the user's command.
        """
        try:
            from .telemetry_context import record_command

            record_command(ctx)
        except Exception:
            pass

    @abstractmethod
    def handle(
        self,
        config: Config,
        auth_manager: AuthManager,
        client: DeepgramClient,
        **kwargs: Any,
    ) -> Any:
        """Handle the command execution.

        Args:
            config: Configuration manager
            auth_manager: Authentication manager
            client: Deepgram client
            **kwargs: Command arguments and options

        Returns:
            Command result (optional)
        """
        pass

    def get_arguments(self) -> list[dict[str, Any]]:
        """Get command arguments and options.

        Returns:
            List of argument/option definitions
        """
        return []

    def output_result(self, result: Any, config: Config) -> None:
        """Output command result in the configured format.

        Args:
            result: Command result
            config: Configuration manager
        """
        if result is None:
            return

        with TimingContext("result_formatting"):
            from .output import get_output_format

            output_format = get_output_format()

            # Unwrap Pydantic models for serialisation
            # local import to avoid circulars
            from pydantic import BaseModel as _PydanticBaseModel

            if isinstance(result, _PydanticBaseModel):
                result = result.model_dump()
            elif (
                isinstance(result, list)
                and result
                and isinstance(result[0], _PydanticBaseModel)
            ):
                result = [item.model_dump() for item in result]

        with TimingContext(f"output_{output_format}"):
            if output_format == "default":
                # Commands handle their own display in default mode;
                # only emit structured output when explicitly requested.
                return
            elif output_format == "json":
                self._output_json(result)
            elif output_format == "yaml":
                self._output_yaml(result)
            elif output_format == "table":
                self._output_table(result)
            elif output_format == "csv":
                self._output_csv(result)
            else:
                # Diagnostics belong on stderr even here, or the complaint about
                # the format corrupts the payload we fall back to.
                stderr_console.print(
                    f"[red]Unknown output format:[/red] {output_format}"
                )
                self._output_json(result)

    def _write_payload(self, text: str) -> None:
        """Write already-serialised machine-readable text to stdout verbatim.

        Rich's default print would treat square brackets as style markup and
        silently delete them, so a key comment of "[ci] runner" would lose the
        "[ci]". It would also hard-wrap at the console width, injecting newlines
        into the middle of a value. Both corrupt the payload, so markup,
        highlighting and wrapping are all off. Routed through `console` rather
        than `sys.stdout` so `--quiet` still suppresses output.
        """
        console.print(text, markup=False, highlight=False, soft_wrap=True)

    def _output_json(self, result: Any) -> None:
        """Output result as JSON."""
        import json
        from datetime import date, datetime

        def _default(obj: Any) -> str:
            if isinstance(obj, (datetime, date)):
                return obj.isoformat()
            return str(obj)

        if isinstance(result, dict | list):
            if console.is_terminal:
                # A person reading a terminal: highlighted.
                console.print_json(json.dumps(result, indent=2, default=_default))
                return
            # A pipe or file: the same text rich would print, in one write
            # (rich's renderer takes seconds on a large result).
            from .output import _output_config

            if _output_config["quiet"]:
                return
            stream = console.file
            stream.write(
                json.dumps(result, indent=2, ensure_ascii=False, default=_default)
                + "\n"
            )
            stream.flush()
        else:
            console.print(
                json.dumps({"result": str(result)}, indent=2, default=_default)
            )

    def _output_yaml(self, result: Any) -> None:
        """Output result as YAML."""
        import yaml

        if isinstance(result, dict | list):
            self._write_payload(yaml.dump(result, default_flow_style=False))
        else:
            self._write_payload(
                yaml.dump({"result": str(result)}, default_flow_style=False)
            )

    def _output_table(self, result: Any) -> None:
        """Output result as table."""
        from rich.table import Table

        if isinstance(result, list) and len(result) > 0 and isinstance(result[0], dict):
            # List of dictionaries - create table
            table = Table(show_header=True, header_style="bold blue")

            # Add columns
            if result:
                for key in result[0]:
                    table.add_column(key.replace("_", " ").title())

                # Add rows
                for item in result:
                    table.add_row(*[str(item.get(key, "")) for key in result[0]])

            console.print(table)

        elif isinstance(result, dict):
            # Dictionary - create key-value table
            table = Table(show_header=True, header_style="bold blue")
            table.add_column("Key")
            table.add_column("Value")

            for key, value in result.items():
                table.add_row(key.replace("_", " ").title(), str(value))

            console.print(table)

        else:
            # Fallback to JSON
            self._output_json(result)

    def _output_csv(self, result: Any) -> None:
        """Output result as CSV."""
        import csv
        import io

        if isinstance(result, list) and len(result) > 0 and isinstance(result[0], dict):
            # List of dictionaries
            output = io.StringIO()
            dict_writer = csv.DictWriter(output, fieldnames=result[0].keys())
            dict_writer.writeheader()
            dict_writer.writerows(result)
            self._write_payload(output.getvalue())

        elif isinstance(result, dict):
            # Dictionary
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(["Key", "Value"])
            for key, value in result.items():
                writer.writerow([key, value])
            self._write_payload(output.getvalue())

        else:
            # Fallback to JSON
            self._output_json(result)

    def can_prompt(self) -> bool:
        """Whether this run may ask a question at all.

        False in an agentic or non-interactive context, for a command that
        isn't CI-friendly, and when the command was given any input (see
        ``is_guided``). A command that must not fall back to a default
        answers an unanswerable prompt itself (``confirmation_required``).
        """
        return not (
            _agentic or not self.ci_friendly or not getattr(self, "_guided", True)
        )

    def confirm(self, message: str, default: bool = False) -> bool:
        """Ask for user confirmation.

        Args:
            message: Confirmation message
            default: Default value if user just presses Enter

        Returns:
            True if confirmed, False otherwise; ``default`` when
            ``can_prompt()`` is False
        """
        if not self.can_prompt():
            return default

        try:
            return click.confirm(message, default=default)
        except click.Abort:
            return False

    def prompt(
        self,
        message: str,
        default: str | None = None,
        hide_input: bool = False,
    ) -> str:
        """Prompt user for input.

        Args:
            message: Prompt message
            default: Default value
            hide_input: Whether to hide input (for passwords)

        Returns:
            User input
        """
        if (
            _agentic or not self.ci_friendly or not getattr(self, "_guided", True)
        ) and default is not None:
            return default

        try:
            return str(click.prompt(message, default=default, hide_input=hide_input))
        except click.Abort:
            raise click.ClickException("User cancelled input")

    def validate_file_path(self, file_path: str) -> bool:
        """Validate that a file path exists and is readable.

        Args:
            file_path: Path to validate

        Returns:
            True if valid, False otherwise
        """
        from pathlib import Path

        path = Path(file_path)
        return path.exists() and path.is_file()

    def validate_url(self, url: str) -> bool:
        """Validate URL format.

        Args:
            url: URL to validate

        Returns:
            True if valid, False otherwise
        """
        import re

        url_pattern = re.compile(
            r"^https?://"  # http:// or https://
            # domain...
            r"(?:(?:[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.)+[A-Z]{2,6}\.?|"
            r"localhost|"  # localhost...
            r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})"  # ...or ip
            r"(?::\d+)?"  # optional port
            r"(?:/?|[/?]\S+)$",
            re.IGNORECASE,
        )

        return url_pattern.match(url) is not None
