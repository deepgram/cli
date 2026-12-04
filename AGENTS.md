# Working in this repository

Guidance for AI coding agents, and a fast orientation for people. It says what
the project guarantees, how to check your work, and where your authority ends.
[CONTRIBUTING.md](CONTRIBUTING.md) has the contributor workflow and the release
mechanics; [REVIEW.md](REVIEW.md) has the review rubric. This file does not
repeat them.

## What this is

`dg` (the `deepctl` distribution) is the Deepgram CLI: Python 3.10+, a `uv`
workspace of 30 first-party packages that ship at one version.

| Path | Holds |
|---|---|
| `src/deepctl/` | Entry point, lazy command loading, the command manifest and help specs |
| `packages/deepctl-core/` | Config, credentials, transport, output, agent detection, the command base classes |
| `packages/deepctl-cmd-*/` | One package per command |
| `packages/deepctl-plugin-example/` | The third-party plugin fixture; versions on its own |
| `npm/` | The `@deepgram/cli` launcher (Node) |
| `web/` | The website |
| `bench/` | Benchmark harness and its gates |
| `tests/` | Cross-package tests; each package also has `tests/` |

## Check your work

One command runs what CI's lint, lockstep and test jobs run:

```bash
make verify                       # everything
make verify-fast                  # everything except the test suite
make verify ARGS="--json"         # one JSON document on stdout
make verify ARGS="--only lint types"
```

With `--json`, every failure is a finding with a file, a line, a rule and,
where one exists, the command that fixes it. Work the loop: run it, fix what it
reports, run it again.

- Run `make verify-fast` after each change and `make verify` before you call
  the work done.
- Stop after three rounds on the same failure. Report what you tried and the
  findings that remain; do not keep going.
- Never make a check pass by weakening it. Editing a golden file, an
  allowlist, `bench/gates.json`, a test's expectation or a skip marker is a
  change to the project's rules. Do it only when the new behaviour is the
  point of the change, and say so in the PR description.

CI also builds every package, installs at the lowest allowed dependency
versions, and runs the npm launcher on three operating systems. `make verify`
does not; a change to packaging, dependency floors or `npm/` needs CI.

## What must stay true

Most of these are enforced by a test, named in brackets. The test's docstring
holds the reason; read it before changing the behaviour. A rule with no test
named is held by review. Each rule says what its test checks and no more: do
not read a wider rule into it.

**Output**

- Warnings, errors and notices go to stderr, and each warning prints once. In
  a machine format (`-o json`, `yaml`, `csv`), stdout holds the result and
  nothing else (`tests/unit/test_stream_discipline.py`).
- Exit codes: `0` success, `1` error, `2` cancelled. Callers branch on them.
  `tests/unit/test_main.py` covers the root handlers; a command's own paths
  are held by review.
- Output must not fail on a stream whose encoding lacks a character, such as
  cp1252 on Windows (`tests/unit/test_output_encoding.py`).

**Help and the manifest**

- Each built-in command has a fragment in `src/deepctl/_manifest.d/`. Its
  `help` block is the command's `--help` as data, and must match the command
  byte for byte (`tests/unit/test_help_parity.py`,
  `tests/unit/test_manifest.py`). After changing a command's options or help
  text, run `uv run python -m deepctl._manifest_build --write-help`.
- Every example a command advertises must parse against its real options
  (`tests/unit/test_command_examples.py`). Agents are handed those examples.

**Startup cost**

- Command modules import no network stack at module level: `asyncio`, `ssl`,
  `httpx`, `websockets` and the Deepgram SDK belong inside the functions that
  use them (`tests/unit/test_command_imports.py`).
- `dg --version` and the `dg mcp` handshake start without Click or
  `deepctl_core` (`tests/unit/test_import_budget.py`, `bench/gates.json`).

**Dependencies and versions**

- Every runtime dependency, direct or transitive, is named in
  `tests/unit/dependency_allowlist.txt`. `numpy`, `ffmpeg-python`, `future`
  and `aiohttp` must not come back
  (`tests/unit/test_dependency_allowlist.py`).
- All first-party packages share one version and pin each other with `==`.
  `make floors-check` fails on drift and `make floors-fix` repairs it.

**Credentials and trust**

- Shipped text never shows an API key on a `dg` command line or in an MCP
  config's `args`: the READMEs, the website, the sources and the help specs.
  `dg login --api-key` is the one exemption
  (`tests/unit/test_mcp_docs_lint.py`). This is about what docs and examples
  show. The root `--api-key` option exists and is not a violation.
- A user config that fails to parse never has its content shown; a line can
  hold a key (`tests/unit/test_config_load_errors.py`).
- A base URL from `--base-url` or `DEEPGRAM_BASE_URL` is never saved to config
  (`tests/unit/test_base_url_persistence.py`).
- User-facing strings about hosts, credentials and config live in
  `deepctl_core/messages.py`, keyed by message ID. Hints from the host check
  in agent mode never name a config key, environment variable or flag an
  agent could use to approve its own host
  (`packages/deepctl-core/tests/unit/test_agent_hints.py`).
- `deepctl_core/agents.py` is the one table for detecting agents
  (`packages/deepctl-core/tests/unit/test_agents.py`). `is_agentic()` decides
  presentation and prompts; `is_ai_agent()` decides trust, and trust follows
  the raw agent markers, never `DG_AGENT`
  (`packages/deepctl-core/tests/unit/test_agent_trust.py`). Do not use one
  for the other's job.

**Docs**

- Shipped text must not promise `dg mcp` behaviour it doesn't have
  (`tests/unit/test_mcp_docs_lint.py`).
- Sub-package READMEs and the marked sections of the root README are
  generated. Run `make readmes`; do not edit them by hand.

**Tests**

- Tests run with `DEEPGRAM_*` variables stripped and telemetry off
  (`conftest.py`).
- The live end-to-end suite in `tests/e2e/` calls the real API and is opt-in.
  Do not set `RUN_LIVE_E2E` or `RUN_LIVE_E2E_PRODUCTION`.

## Changing things

- **A new command or package:** follow "Adding a New Command" in
  [CONTRIBUTING.md](CONTRIBUTING.md). It lists every file that has to change.
- **A flag, option, output shape, exit code, environment variable or config
  key:** this is public surface. Prefer adding the new form and deprecating
  the old one over changing it in place.
- **Commits:** Conventional Commits. release-please builds the changelog and
  picks the version bump from them, so `feat` versus `fix` is a decision, not
  a label.
- **Pull requests:** one purpose each, small enough to read in one sitting.

## Where your authority ends

You may read anything in the repository, and edit code, tests and docs on a
working branch. Leave these to a person unless one has asked you for exactly
that:

- Merging, releasing, or pushing to `main`.
- Changing workflow `permissions`, `allowed_non_write_users`, or anything
  else under `.github/` that decides who or what can act on the repository.
- Loosening a gate, allowlist or golden file, as described above.
- Anything that needs a real API key or reaches a real Deepgram account.

When you are blocked, stop and leave the work legible: what is done, what is
not, and what you found.
