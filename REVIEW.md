# Review rubric

What a review of a pull request in this repository looks for, written so a
person or an agent can apply it and so each finding can be traced to a rule.
[AGENTS.md](AGENTS.md) lists what the project guarantees and which test
enforces each guarantee; read it first.

## Who decides what

- **CI decides validity.** Formatting, lint, types, lockstep versions and the
  test suite either pass or fail. A reviewer does not repeat them.
- **The reviewer judges fitness.** Is this the right change, made safely, for
  the people and agents who use `dg`? That is what the rules below are for.
- **A person decides whether to merge.** An agent's review is advice. It does
  not approve, request changes, or block.

## Before reviewing

1. Read the PR description and any linked issue. The review is against what
   the change set out to do.
2. Read the whole diff, and every file it changes. No change is too large
   for that: a large one takes more reading. If something kept you from part
   of it, say which files you did not cover.
3. Check whether the PR changes any check: a test, a golden file,
   `tests/unit/dependency_allowlist.txt`, `bench/gates.json`, a workflow. If
   it does, review that change first (rule `TEST-2`).

## Rules

Severity says how much a finding should weigh with the person merging:
`blocker` (do not merge as is), `should-fix`, or `note`. A fourth label,
`pre-existing`, marks a problem in code this PR did not change. It is worth
knowing about and is not the author's to fix here.

### Public surface

| Rule | Look for | Default severity |
|---|---|---|
| `CLI-1` | A flag, option, default, output shape (`-o json`, `yaml`, `csv`, `text`), exit code, environment variable, config key or plugin API changed in place, with no deprecation path and no `!` or `BREAKING CHANGE` in the commit. | blocker |
| `CLI-2` | A new code path that writes diagnostics to stdout, or a result to stderr, in a place the stream tests do not reach. | should-fix |
| `CLI-3` | A new prompt with no flag that answers it, a destructive action that runs without `--yes`, or behaviour that only works with a terminal attached. | should-fix |
| `CLI-4` | Agent mode treated as a trust signal, or a trust decision made from `is_agentic()`. | blocker |

For a PR that changes many signatures, the step-by-step procedure in
[.github/prompts/pr-interface-review.md](.github/prompts/pr-interface-review.md)
goes deeper than `CLI-1`.

### Security

| Rule | Look for | Default severity |
|---|---|---|
| `SEC-1` | A credential that can reach a log, an error message, a command line, a saved file it should not be in, or a host that is not a Deepgram API host. | blocker |
| `SEC-2` | A weaker host or config trust rule, or a hint that tells an agent how to approve something a person must approve. | blocker |
| `SEC-3` | In `.github/`: wider workflow `permissions`, a new `allowed_non_write_users`, an action not pinned to a commit, or a secret reachable from a fork's pull request. | blocker |

### Cost

| Rule | Look for | Default severity |
|---|---|---|
| `PERF-1` | A module-level import of a heavy or network module, or new work on a fast path (`--version`, `--help`, the `dg mcp` handshake). | should-fix |
| `DEP-1` | A new runtime dependency. Is it needed, and does the PR say why? An allowlist edit with no explanation is a finding. | should-fix |

### Tests and checks

| Rule | Look for | Default severity |
|---|---|---|
| `TEST-1` | A behaviour change with no test, or a bug fix with no test that fails without it. | should-fix |
| `TEST-2` | A check made weaker: a deleted or loosened test, an edited golden file, allowlist or gate, a new skip. Acceptable only when the new behaviour is the stated point of the PR. | blocker |

### Correctness and portability

| Rule | Look for | Default severity |
|---|---|---|
| `BUG-1` | A logic error. Name the input or state that triggers it and what goes wrong. | by impact |
| `XP-1` | Code that assumes POSIX: paths, signals, file modes, encodings, or a shell. CI runs on Linux, macOS and Windows. | should-fix |

### Docs and release

| Rule | Look for | Default severity |
|---|---|---|
| `DOC-1` | Help text, an example, the README or the website left describing the old behaviour, or describing behaviour that does not exist. | should-fix |
| `REL-1` | A commit type that does not match the change (`fix` for a new feature, `chore` for a user-visible change). The type sets the version bump and the changelog section. | should-fix |
| `REL-2` | A new package missing a step from "Adding a New Command" in [CONTRIBUTING.md](CONTRIBUTING.md). | should-fix |

### Scope

| Rule | Look for | Default severity |
|---|---|---|
| `SCOPE-1` | More than one purpose in one PR: changes that could be merged, released or reverted apart. Name the purposes. The size of a change is not a finding. | note |

## What not to raise

- Anything a required check already enforces: formatting, import order, lint
  rules, type errors.
- Style or naming preferences that no rule here covers.
- Praise, summaries of the diff, or restatements of the PR description.
- A guess. If you cannot name the line and say what goes wrong, it is not a
  finding.

"No findings" is a complete review.

## Files to skip

These are generated. Do not report findings in them. If one is wrong, the
finding belongs on its source or its generator.

- `uv.lock` and `web/package-lock.json`.
- `packages/*/README.md`, and the sections of the root `README.md` between
  `<!-- BEGIN:... -->` and `<!-- END:... -->` markers. `make readmes` writes
  them.
- The `help` block of each fragment in `src/deepctl/_manifest.d/`.
  `uv run python -m deepctl._manifest_build --write-help` writes it.

Golden files, `tests/unit/dependency_allowlist.txt` and `bench/gates.json` are
not on this list. A change to one of them is reviewed first (rule `TEST-2`).

## What a finding contains

Every finding has the same fields, so a person can check it and an agent can
act on it. An invented example:

```json
{
  "rule": "CLI-2",
  "severity": "should-fix",
  "file": "packages/deepctl-cmd-usage/src/deepctl_cmd_usage/command.py",
  "line": 118,
  "claim": "The retry notice is printed with the stdout console.",
  "evidence": "`dg usage -o json` with a 429 from the API prints the notice before the JSON, so stdout no longer parses.",
  "suggestion": "Print it with `stderr_console`.",
  "confidence": "high"
}
```

- `rule` is an ID from this file. A finding that fits no rule is either not a
  finding or a reason to add a rule.
- `evidence` is a concrete scenario or the text of the rule broken, not a
  feeling.
- `confidence` is `high`, `medium` or `low`. Report a `low` finding only when
  its severity would be `blocker`.

Report at most ten findings, most severe first. If there are more, say so.

Open the review with a count by severity, such as "1 blocker, 2 should-fix",
or with "No findings". The findings follow, and nothing else.

## Reviewing again

A review and its fixes have to converge. When a PR is reviewed a second time:

- Review what changed since the last review, not the whole diff again.
- Do not repeat a finding already posted. If it was not answered, it stands.
- When one mistake appears in several places, report it once. Put the finding
  on the first place and list the others in `evidence`, so one fix covers
  them all.
- After three rounds of review and fixes on one PR, raise no new findings.
  Say that the approach needs a person's look, and stop.

## Changing this rubric

This file is the reviewer's whole brief, so it changes the way code does: by
pull request.

- When a person overrules a finding, or catches something a review missed,
  that is a signal about a rule. Tighten the rule, add one, or remove one.
- When a rule can be checked mechanically, turn it into a test and delete it
  from here. A test is cheaper and more reliable than a reviewer.
- An agent's reviews stay advisory until a person decides otherwise, rule by
  rule, on the evidence of how its findings have held up.
