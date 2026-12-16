## Telemetry

When a command fails with an unexpected error, dg sends one error report to Deepgram's Sentry project. Nothing is sent when a command succeeds, `--help` and `--version` included, or for a usage error or another error dg reports to you. Nothing is sent either until dg has told you about this: the first run at a terminal prints a one-time notice, and reports start with the run after it.

A report holds the exception type, the module, function and line number of each stack frame, the command path, the names of the flags used, and the dg version, operating system, CPU architecture and Python version. It never holds flag values or arguments, file names or paths, environment variables, API keys, request or response data, error messages, log output, variable values, your hostname or your username. [docs/telemetry.md](docs/telemetry.md) lists every field.

To turn it off, pass `--no-telemetry` for one command, set `DEEPCTL_TELEMETRY_DISABLED=1` or `DO_NOT_TRACK=1`, or put `telemetry.enabled: false` in your `config.yaml`. It is off whenever `CI` is set. To see a report instead of sending it, run a command with `DEEPCTL_TELEMETRY=log`. The last line of `dg --help` says whether telemetry is on.
