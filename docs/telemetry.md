# Telemetry

When a command fails with an unexpected error, dg sends one error report to Deepgram's Sentry project (`deepgram-cli`). That is all the telemetry dg has: it sends no usage data, and nothing at all when a command succeeds. dg also contacts the Deepgram API for the commands you run, and pypi.org to check for updates.

Reporting is on by default, and dg tells you so once before it sends anything. This page describes when a report is sent, the switches that turn reporting off, and the exact fields of a report. The last line of `dg --help` says whether it is on.

## When it runs

- **Not before dg has told you.** The first time you run a command at a terminal, dg prints a one-time notice on stderr that says reporting is on and how to turn it off. That run sends nothing, and neither does any run before it; reports start with the next run. The notice isn't printed under `--quiet`, for `--help`, or when dg isn't run by a person at a terminal (a script, a container, an AI agent session), so an install that is only ever used that way never sends a report.
- **At most one report per run**, and only for an unexpected error. Nothing is reported when a command succeeds, `--help` and `--version` included, or for a usage error or another error dg reports to you.
- **No network or reporting code on the success path.** The reporting library is loaded only after an unexpected error, so a command that succeeds opens no connection for telemetry.
- **A short time budget.** dg waits about 0.6 s at most for a report, loading included, and doesn't wait at all when no report was queued.
- **No proxy.** A report goes straight to Sentry and doesn't use a proxy from your environment or system settings. If Sentry can't be reached that way, the report is dropped.

## Turn it off

Any one of these turns reporting off. They are checked in this order:

| Switch | Scope |
|---|---|
| `--no-telemetry` | One command |
| `DEEPCTL_TELEMETRY_DISABLED=1` | A shell session, a CI job |
| `DEEPCTL_TELEMETRY=off` | A shell session, a CI job |
| `DO_NOT_TRACK=1` | Every tool that follows the [Console Do Not Track](https://consoledonottrack.com/) convention |
| `CI` set (as CI services do) | Any CI job |
| `telemetry.enabled: false` in your `config.yaml` | Always |

For `DEEPCTL_TELEMETRY_DISABLED`, `DO_NOT_TRACK` and `CI`, any value except an empty one, `0`, `false`, `no` or `off` turns reporting off. `DEEPCTL_TELEMETRY` turns it off when set to `off`, `0`, `false`, `no` or `disabled`; `log` is described below, and any other value changes nothing. A config file dg won't load (unreadable, too large, not valid YAML, a repeated `telemetry` key, or one dg doesn't trust in an AI agent session) counts as turned off too. A project's `deepgram.yaml` can't change these settings.

Reporting is also off when dg runs from a source checkout (an editable install, such as `uv sync` or `pip install -e .`). dg reads that from its own install metadata, so there is nothing to set.

`DEEPCTL_TELEMETRY_DSN` is for tests and local development. Set to a sink on this machine (a loopback address such as `127.0.0.1`), it replaces Sentry as the destination. Set to anything else, an empty value included, it turns reporting off; it can't send reports to another host. A local sink doesn't wait for the first-run notice, since nothing leaves your machine.

## See a report

Run a command with `DEEPCTL_TELEMETRY=log`. If it fails with an unexpected error and reporting is on, dg prints the report to stderr as one JSON line and sends nothing. This works before the first-run notice has been shown too.

```sh
DEEPCTL_TELEMETRY=log dg listen recording.wav
```

## Field schema

A report holds these fields and nothing else. A value that doesn't match its expected shape (an identifier, a version string, a command path) is dropped, never shortened or escaped. Names from code outside dg and the libraries it calls, such as a plugin's, are sent as `<other>`, and a plugin command's path and flag names are left out.

<!-- fields:start -->
| Field | Contents |
|---|---|
| `event_id` | Random report ID (32 hex characters) |
| `timestamp` | When the error happened |
| `platform` | Always `python` |
| `level` | Always `error` |
| `release` | `deepctl@` and the dg version |
| `environment` | Always `production` |
| `sdk.name` | Name of the reporting library |
| `sdk.version` | Version of the reporting library |
| `tags.cmd.path` | Command path, such as `dg listen` (dg's own commands only) |
| `tags.cmd.flags` | Names of the flags used, never their values, such as `--model,--output` (dg's own commands only) |
| `tags.cli.os` | Operating system, such as `Darwin` |
| `tags.cli.arch` | CPU architecture, such as `arm64` |
| `tags.cli.python` | Python version, such as `3.12.4` |
| `exception.values[].type` | Exception type, and the type of each exception that led to it |
| `exception.values[].mechanism.type` | How the error was caught, such as `generic` |
| `exception.values[].mechanism.handled` | Whether dg caught it |
| `exception.values[].stacktrace.frames[].module` | Module of each stack frame |
| `exception.values[].stacktrace.frames[].function` | Function of each stack frame |
| `exception.values[].stacktrace.frames[].lineno` | Line number of each stack frame |
<!-- fields:end -->

A report never holds flag values or arguments, file names or paths, environment variables, API keys, request or response data, error messages, log output, variable values, source code, your hostname or your username.

A test (`packages/deepctl-telemetry/tests/unit/test_contract.py`) sends a report through the real error path and checks that its fields are exactly the ones in this table.
