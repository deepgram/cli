#!/usr/bin/env python3
"""Run the checks CI's lint, lockstep and test jobs run, and report findings.

One entry point for a person or a coding agent to learn whether a change is
acceptable, before CI says so. Each check is the command CI runs
(`.github/workflows/test.yml`), asked for machine-readable output where the
tool has one, and every failure becomes a finding: a file, a line, a rule, a
message and, where there is one, the command that fixes it.

    uv run python scripts/verify.py                  # every check, human report
    uv run python scripts/verify.py --json           # one JSON document on stdout
    uv run python scripts/verify.py --skip tests     # everything but the test suite
    uv run python scripts/verify.py --only lint types
    uv run python scripts/verify.py --list

stdout carries the report and nothing else; progress goes to stderr. The exit
code is 0 when every check that ran passed and 1 otherwise. A check's status
comes from its command's exit code, never from whether findings could be
parsed, so output this script fails to understand is still a failure: the
tail of the raw output is reported in place of findings.

The JSON document is described by `docs/contracts/verify.schema.json`.

Not covered here, and still required by CI: the package build, the install at
the lowest allowed dependency versions, and the npm launcher jobs.
"""

from __future__ import annotations

import argparse
import glob
import io
import json
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

REPO = Path(__file__).resolve().parents[1]

# What CI lints and type-checks. tests/unit/test_verify.py holds this, and the
# commands built from it, against .github/workflows/test.yml.
SOURCES = ("src/", "packages/*/src", "scripts/")

SCHEMA_VERSION = 1
OUTPUT_TAIL_LINES = 40
DETAIL_TAIL_LINES = 30


@dataclass(frozen=True)
class Finding:
    """One thing to fix."""

    rule: str
    message: str
    file: str | None = None
    line: int | None = None
    column: int | None = None
    hint: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class Run:
    """What a check's command did."""

    returncode: int
    stdout: str
    stderr: str
    report: Path | None = None


@dataclass(frozen=True)
class Check:
    """One check: the command, how to read its failures, and how to fix them.

    `ci` is the command as `.github/workflows/test.yml` spells it, or None for
    a check CI runs some other way (the manifest check through the unit
    tests, the tests through an explicit list of paths).
    """

    name: str
    summary: str
    command: tuple[str, ...]
    parse: Callable[[Run], list[Finding]]
    ci: str | None = None
    fix: str | None = None
    paths: tuple[str, ...] = ()
    junit: bool = False


@dataclass
class Result:
    name: str
    status: str
    command: str
    seconds: float
    fix: str | None = None
    findings: list[Finding] = field(default_factory=list)
    output: str | None = None


def relative(path: str) -> str:
    """`path` relative to the repository, with forward slashes."""
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            candidate = candidate.resolve().relative_to(REPO)
        except ValueError:
            return candidate.as_posix()
    return candidate.as_posix()


def tail(text: str, lines: int) -> str:
    return "\n".join(text.rstrip().splitlines()[-lines:])


# -- parsers -----------------------------------------------------------------


def parse_ruff(run: Run) -> list[Finding]:
    """`ruff check` and `ruff format --check` with `--output-format json`."""
    findings = []
    for item in json.loads(run.stdout):
        fix = item.get("fix") or {}
        location = item.get("location") or {}
        findings.append(
            Finding(
                rule=item.get("code") or "syntax-error",
                message=item["message"],
                file=relative(item["filename"]),
                line=location.get("row"),
                column=location.get("column"),
                hint=fix.get("message"),
            )
        )
    return findings


def parse_mypy(run: Run) -> list[Finding]:
    """`mypy --output json`: one JSON object per line."""
    findings = []
    for line in run.stdout.splitlines():
        if not line.startswith("{"):
            continue
        item = json.loads(line)
        if item.get("severity") != "error":
            continue
        column = item.get("column")
        findings.append(
            Finding(
                rule=item.get("code") or "mypy",
                message=item["message"],
                file=relative(item["file"]),
                line=item.get("line"),
                # mypy's JSON counts columns from 0, and uses -1 for "none".
                column=column + 1 if isinstance(column, int) and column >= 0 else None,
                hint=item.get("hint"),
            )
        )
    return findings


def parse_lockstep(run: Run) -> list[Finding]:
    """`scripts/check_dependency_floors.py`: `  - where: message` on stderr."""
    findings = []
    for line in run.stderr.splitlines():
        if not line.startswith("  - "):
            continue
        where, _, message = line[4:].partition(": ")
        if message and (REPO / where).is_file():
            findings.append(Finding(rule="lockstep", message=message, file=where))
        else:
            findings.append(Finding(rule="lockstep", message=line[4:]))
    return findings


def parse_readmes(run: Run) -> list[Finding]:
    """`scripts/generate_readmes.py --check`: `  <path> — out of date`."""
    findings = []
    for line in run.stdout.splitlines():
        name, marker, _ = line.strip().partition(" — out of date")
        if not marker:
            continue
        file = name if name == "README.md" else f"packages/{name}"
        findings.append(
            Finding(
                rule="readme-stale",
                message="generated README is out of date",
                file=file,
            )
        )
    return findings


def parse_manifest(run: Run) -> list[Finding]:
    """`python -m deepctl._manifest_build --check`: `manifest: ...` on stderr."""
    return [
        Finding(rule="manifest", message=line[len("manifest: ") :])
        for line in run.stderr.splitlines()
        if line.startswith("manifest: ")
    ]


def parse_junit(run: Run) -> list[Finding]:
    """pytest's JUnit XML (`junit_family=xunit1`, which records file and line)."""
    if run.report is None:
        return []
    findings = []
    for case in ET.parse(run.report).getroot().iter("testcase"):
        for outcome in case:
            if outcome.tag not in ("failure", "error"):
                continue
            file = case.get("file")
            line = case.get("line")
            name = case.get("name") or case.get("classname") or "test"
            message = (outcome.get("message") or outcome.tag).strip()
            findings.append(
                Finding(
                    rule=f"test-{outcome.tag}",
                    message=f"{name}: {message.splitlines()[0] if message else outcome.tag}",
                    file=relative(file) if file else None,
                    # pytest counts lines from 0.
                    line=int(line) + 1 if line is not None else None,
                    hint=f"uv run pytest {relative(file)}" if file else None,
                    detail=tail(outcome.text or "", DETAIL_TAIL_LINES) or None,
                )
            )
    return findings


# -- checks ------------------------------------------------------------------

PYTHON = "python"

CHECKS: tuple[Check, ...] = (
    Check(
        name="format",
        summary="ruff format --check",
        command=(PYTHON, "-m", "ruff", "format", "--check", "--output-format", "json"),
        paths=SOURCES,
        parse=parse_ruff,
        ci=f"ruff format --check {' '.join(SOURCES)}",
        fix="make format",
    ),
    Check(
        name="lint",
        summary="ruff check",
        command=(PYTHON, "-m", "ruff", "check", "--output-format", "json"),
        paths=SOURCES,
        parse=parse_ruff,
        ci=f"ruff check {' '.join(SOURCES)}",
        fix="make lint-fix",
    ),
    Check(
        name="types",
        summary="mypy (strict)",
        command=(PYTHON, "-m", "mypy", "--output", "json"),
        paths=SOURCES,
        parse=parse_mypy,
        ci=f"mypy {' '.join(SOURCES)}",
    ),
    Check(
        name="lockstep",
        summary="one version and exact pins across first-party packages",
        command=(PYTHON, "scripts/check_dependency_floors.py"),
        parse=parse_lockstep,
        ci="make floors-check",
        fix="make floors-fix",
    ),
    Check(
        name="readmes",
        summary="generated READMEs are current",
        command=(PYTHON, "scripts/generate_readmes.py", "--check"),
        parse=parse_readmes,
        ci="make readmes-check",
        fix="make readmes",
    ),
    Check(
        name="manifest",
        summary="command manifest and help blocks match the commands",
        command=(PYTHON, "-m", "deepctl._manifest_build", "--check"),
        parse=parse_manifest,
        fix="uv run python -m deepctl._manifest_build --write-help",
    ),
    Check(
        name="tests",
        summary="the test suite (several minutes)",
        command=(PYTHON, "-m", "pytest", "-q", "--timeout=300"),
        parse=parse_junit,
        junit=True,
    ),
)

NAMES = tuple(check.name for check in CHECKS)


def expand(paths: Sequence[str]) -> list[str]:
    """Expand the globs in `paths` the way the shell does for CI."""
    expanded: list[str] = []
    for path in paths:
        if "*" in path:
            expanded.extend(sorted(glob.glob(path, root_dir=REPO)))
        else:
            expanded.append(path)
    return expanded


def execute(argv: Sequence[str]) -> Run:
    """Run one command from the repository root and capture what it prints."""
    done = subprocess.run(
        list(argv),
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return Run(done.returncode, done.stdout, done.stderr)


def shown(check: Check) -> str:
    """The command as a person would type it, globs unexpanded."""
    return " ".join([*check.command, *check.paths])


def run_check(check: Check, runner: Callable[[Sequence[str]], Run] = execute) -> Result:
    argv = [sys.executable if part == PYTHON else part for part in check.command]
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="dg-verify-") as scratch:
        report = Path(scratch) / "junit.xml" if check.junit else None
        if report is not None:
            argv += [f"--junitxml={report}", "-o", "junit_family=xunit1"]
        try:
            run = runner([*argv, *expand(check.paths)])
        except OSError as exc:
            return Result(
                check.name,
                "fail",
                shown(check),
                round(time.monotonic() - started, 2),
                output=f"could not run the command: {exc}",
            )
        if report is not None and report.is_file():
            run = Run(run.returncode, run.stdout, run.stderr, report)
        result = Result(check.name, "pass", shown(check), 0.0)
        if run.returncode != 0:
            result.status = "fail"
            result.fix = check.fix
            try:
                result.findings = check.parse(run)
            except (
                ValueError,
                LookupError,
                TypeError,
                AttributeError,
                OSError,
                ET.ParseError,
            ):
                result.findings = []
            if not result.findings:
                result.output = tail(f"{run.stdout}\n{run.stderr}", OUTPUT_TAIL_LINES)
    result.seconds = round(time.monotonic() - started, 2)
    return result


# -- reports -----------------------------------------------------------------


def document(results: Sequence[Result]) -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "ok": all(result.status != "fail" for result in results),
        "checks": [asdict(result) for result in results],
    }


def location(finding: Finding) -> str:
    if finding.file is None:
        return ""
    parts = [finding.file]
    if finding.line is not None:
        parts.append(str(finding.line))
        if finding.column is not None:
            parts.append(str(finding.column))
    return ":".join(parts)


def render(result: Result) -> str:
    """One check, for a person."""
    head = f"{result.status.upper():<7} {result.name:<9}"
    if result.status == "skipped":
        return head.rstrip()
    head += f" {result.seconds:>7.2f}s"
    if result.status == "pass":
        return head
    count = len(result.findings)
    if count:
        head += f"  {count} finding{'s' if count != 1 else ''}"
    if result.fix:
        head += f"  (fix: {result.fix})"
    lines = [head]
    for finding in result.findings:
        where = location(finding)
        lines.append(
            f"  {where + '  ' if where else ''}{finding.rule}  {finding.message}"
        )
    if result.output:
        lines.extend(f"  | {line}" for line in result.output.splitlines())
    return "\n".join(lines)


def summary(results: Sequence[Result]) -> str:
    ran = [result for result in results if result.status != "skipped"]
    failed = [result.name for result in ran if result.status == "fail"]
    if failed:
        return f"{len(failed)} of {len(ran)} checks failed: {', '.join(failed)}"
    return f"all {len(ran)} checks passed"


def main(
    argv: Sequence[str] | None = None,
    runner: Callable[[Sequence[str]], Run] = execute,
) -> int:
    parser = argparse.ArgumentParser(
        description="Run the checks CI's lint, lockstep and test jobs run.",
    )
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    parser.add_argument("--list", action="store_true", help="list the checks and exit")
    choose = parser.add_mutually_exclusive_group()
    choose.add_argument(
        "--only", nargs="+", choices=NAMES, metavar="CHECK", help="run only these"
    )
    choose.add_argument(
        "--skip", nargs="+", choices=NAMES, metavar="CHECK", help="run all but these"
    )
    args = parser.parse_args(argv)

    # A test's failure message can hold any character; the report must not
    # fail on a stream whose encoding lacks it.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")

    if args.list:
        for check in CHECKS:
            print(f"{check.name:<9} {check.summary}")
        return 0

    selected = set(args.only or NAMES) - set(args.skip or ())
    results = []
    for check in CHECKS:
        if check.name not in selected:
            result = Result(check.name, "skipped", shown(check), 0.0)
        else:
            # Progress, for a report that only appears at the end (--json)
            # and for the one check that takes minutes.
            if args.json or check.junit:
                print(
                    f"verify: {check.name}: {check.summary}",
                    file=sys.stderr,
                    flush=True,
                )
            result = run_check(check, runner)
        results.append(result)
        if not args.json:
            print(render(result), flush=True)

    if args.json:
        print(json.dumps(document(results), indent=2))
    else:
        print(f"\n{summary(results)}")
    return 0 if all(result.status != "fail" for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
