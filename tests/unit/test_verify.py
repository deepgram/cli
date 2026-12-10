"""Tests for scripts/verify.py, the one command that runs CI's checks locally.

A person or a coding agent decides whether a change is acceptable from what
this script reports, so three things have to hold:

* it checks what CI checks. The commands are held against
  `.github/workflows/test.yml`; a check that passes here and fails there (or
  the reverse) sends the fix loop after the wrong target.
* a failure is never reported as a pass. Status comes from the exit code, and
  output the script can't read is still a failure, with the raw output.
* with `--json`, stdout is one document that matches
  `docs/contracts/verify.schema.json`, and nothing else.

No test here runs ruff, mypy or the suite itself: each check's command is
replaced by a stand-in, so these run wherever the unit tests do.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "verify.py"
SCHEMA = REPO / "docs" / "contracts" / "verify.schema.json"
WORKFLOW = REPO / ".github" / "workflows" / "test.yml"
MAKEFILE = REPO / "Makefile"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("dg_verify_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses looks its module up in sys.modules while the class is built.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


verify = _load()


def check(name: str) -> Any:
    return next(c for c in verify.CHECKS if c.name == name)


def stand_in(returncode: int, stdout: str = "", stderr: str = "") -> Callable[..., Any]:
    """A runner that returns the same result for any command."""

    def runner(argv: Sequence[str]) -> Any:
        runner.calls.append(list(argv))  # type: ignore[attr-defined]
        return verify.Run(returncode, stdout, stderr)

    runner.calls = []  # type: ignore[attr-defined]
    return runner


RUFF_JSON = json.dumps(
    [
        {
            "code": "F401",
            "filename": str(REPO / "packages" / "deepctl-core" / "src" / "a.py"),
            "fix": {"applicability": "safe", "edits": [], "message": "Remove import"},
            "location": {"column": 8, "row": 3},
            "message": "`os` imported but unused",
        },
        {
            "code": None,
            "filename": str(REPO / "scripts" / "b.py"),
            "fix": None,
            "location": {"column": 1, "row": 9},
            "message": "Expected an expression",
        },
    ]
)

MYPY_JSON = "\n".join(
    [
        json.dumps(
            {
                "file": "scripts/b.py",
                "line": 3,
                "column": 11,
                "message": 'Incompatible return value type (got "int", expected "str")',
                "hint": None,
                "code": "return-value",
                "severity": "error",
            }
        ),
        json.dumps(
            {
                "file": "scripts/b.py",
                "line": 3,
                "column": -1,
                "message": "See the docs",
                "hint": None,
                "code": None,
                "severity": "note",
            }
        ),
        "",
    ]
)

JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="1" failures="1" tests="3">
<testcase classname="tests.unit.test_x" name="test_ok" file="tests/unit/test_x.py" line="4"/>
<testcase classname="tests.unit.test_x.TestY" name="test_bad[a-b]" file="tests/unit/test_x.py" line="11">
<failure message="assert 1 == 2&#10; +  where 1 = f()">def test_bad():
&gt;       assert f() == 2
E       assert 1 == 2
tests/unit/test_x.py:14: AssertionError</failure>
</testcase>
<testcase classname="tests.unit.test_z" name="test_z" file="tests/unit/test_z.py" line="0">
<error message="failed on setup with &quot;RuntimeError: café&quot;">boom</error>
</testcase>
</testsuite></testsuites>
"""


class TestParsers:
    def test_ruff_findings_carry_rule_place_and_fix(self) -> None:
        first, second = verify.parse_ruff(verify.Run(1, RUFF_JSON, ""))
        assert (first.rule, first.file, first.line, first.column) == (
            "F401",
            "packages/deepctl-core/src/a.py",
            3,
            8,
        )
        assert first.message == "`os` imported but unused"
        assert first.hint == "Remove import"
        # ruff reports a file it can't parse with no code.
        assert (second.rule, second.hint) == ("syntax-error", None)

    def test_mypy_reports_errors_only_with_one_based_columns(self) -> None:
        (finding,) = verify.parse_mypy(verify.Run(1, MYPY_JSON, ""))
        assert (finding.rule, finding.file, finding.line, finding.column) == (
            "return-value",
            "scripts/b.py",
            3,
            12,
        )

    def test_lockstep_names_the_file_when_the_line_starts_with_one(self) -> None:
        stderr = (
            "lockstep check FAILED:\n"
            "  - pyproject.toml: version is 1.0.0, root is 2.0.0\n"
            "  - release manifest: no entry for '.'\n"
            "\nRun `make floors-fix` to set every version and pin.\n"
        )
        named, unnamed = verify.parse_lockstep(verify.Run(1, "", stderr))
        assert (named.file, named.message) == (
            "pyproject.toml",
            "version is 1.0.0, root is 2.0.0",
        )
        assert (unnamed.file, unnamed.message) == (
            None,
            "release manifest: no entry for '.'",
        )

    def test_readmes_lists_each_stale_file(self) -> None:
        stdout = (
            "  deepctl-cmd-keys/README.md — up to date\n"
            "  deepctl-cmd-usage/README.md — out of date\n"
            "  README.md — out of date\n"
            "\n2 README(s) out of date. Run: make readmes\n"
        )
        findings = verify.parse_readmes(verify.Run(1, stdout, ""))
        assert [f.file for f in findings] == [
            "packages/deepctl-cmd-usage/README.md",
            "README.md",
        ]

    def test_manifest_keeps_the_message_and_its_remedy(self) -> None:
        stderr = (
            "manifest: help blocks out of date (run python -m "
            "deepctl._manifest_build --write-help): usage.json\n"
        )
        (finding,) = verify.parse_manifest(verify.Run(1, "", stderr))
        assert finding.rule == "manifest"
        assert finding.message.startswith("help blocks out of date")
        assert finding.message.endswith("usage.json")

    def test_junit_reports_failures_and_errors_not_passes(self, tmp_path: Path) -> None:
        report = tmp_path / "junit.xml"
        report.write_text(JUNIT, encoding="utf-8")
        failure, error = verify.parse_junit(verify.Run(1, "", "", report))
        assert failure.rule == "test-failure"
        assert failure.message == "test_bad[a-b]: assert 1 == 2"
        # pytest counts lines from 0.
        assert (failure.file, failure.line) == ("tests/unit/test_x.py", 12)
        assert failure.hint == "uv run pytest tests/unit/test_x.py"
        assert failure.detail is not None
        assert failure.detail.endswith("tests/unit/test_x.py:14: AssertionError")
        assert (error.rule, error.line) == ("test-error", 1)
        assert "café" in error.message

    def test_junit_without_a_report_has_no_findings(self) -> None:
        assert verify.parse_junit(verify.Run(2, "", "usage error")) == []


class TestRunCheck:
    def test_a_zero_exit_passes_whatever_was_printed(self) -> None:
        # A passing mypy run can still print notes; they are not findings.
        result = verify.run_check(check("types"), stand_in(0, MYPY_JSON))
        assert (result.status, result.findings, result.fix, result.output) == (
            "pass",
            [],
            None,
            None,
        )

    def test_a_failure_carries_findings_and_the_fix(self) -> None:
        result = verify.run_check(check("lint"), stand_in(1, RUFF_JSON))
        assert result.status == "fail"
        assert [f.rule for f in result.findings] == ["F401", "syntax-error"]
        assert result.fix == "make lint-fix"
        assert result.output is None

    @pytest.mark.parametrize("stdout", ["", "not json", '{"an": "object"}', "[1]"])
    def test_unreadable_output_is_still_a_failure(self, stdout: str) -> None:
        result = verify.run_check(check("lint"), stand_in(1, stdout, "ruff crashed\n"))
        assert result.status == "fail"
        assert result.findings == []
        assert result.output is not None
        assert "ruff crashed" in result.output

    def test_a_failure_with_nothing_to_parse_is_still_a_failure(self) -> None:
        # Exit 1 with a clean report: never a pass.
        result = verify.run_check(check("lockstep"), stand_in(1))
        assert (result.status, result.findings) == ("fail", [])

    def test_a_command_that_cannot_start_fails(self) -> None:
        def runner(argv: Sequence[str]) -> Any:
            raise FileNotFoundError("no such tool")

        result = verify.run_check(check("format"), runner)
        assert result.status == "fail"
        assert result.output is not None
        assert "no such tool" in result.output

    def test_globs_are_expanded_for_the_tool(self) -> None:
        runner = stand_in(0)
        verify.run_check(check("lint"), runner)
        (argv,) = runner.calls  # type: ignore[attr-defined]
        assert argv[0] == sys.executable
        assert "packages/*/src" not in argv
        expanded = [a.replace("\\", "/") for a in argv]
        assert "packages/deepctl-core/src" in expanded
        assert "src/" in expanded
        assert "scripts/" in expanded

    def test_the_tests_check_reads_the_report_pytest_writes(self) -> None:
        def runner(argv: Sequence[str]) -> Any:
            (option,) = [a for a in argv if a.startswith("--junitxml=")]
            Path(option.split("=", 1)[1]).write_text(JUNIT, encoding="utf-8")
            # xunit1 is the family that records each test's file and line.
            assert "junit_family=xunit1" in argv
            return verify.Run(1, "2 failed", "")

        result = verify.run_check(check("tests"), runner)
        assert result.status == "fail"
        assert [f.rule for f in result.findings] == ["test-failure", "test-error"]


class TestReport:
    def test_json_mode_prints_one_valid_document_on_stdout(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import jsonschema  # a test dependency: this must never skip

        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(schema)

        code = verify.main(
            ["--json", "--only", "lint", "types"], stand_in(1, RUFF_JSON)
        )
        captured = capsys.readouterr()
        document = json.loads(captured.out)
        jsonschema.validate(document, schema)

        assert code == 1
        assert document["ok"] is False
        by_name = {c["name"]: c for c in document["checks"]}
        assert list(by_name) == list(verify.NAMES)
        assert by_name["lint"]["status"] == "fail"
        assert by_name["lint"]["findings"][0]["rule"] == "F401"
        # mypy got ruff's output: unreadable, so a failure with the raw text.
        assert by_name["types"]["status"] == "fail"
        assert by_name["types"]["output"]
        assert by_name["tests"]["status"] == "skipped"
        # Progress is on stderr, never in the document's stream.
        assert "verify: lint" in captured.err

    def test_all_passing_exits_zero(self, capsys: pytest.CaptureFixture[str]) -> None:
        import jsonschema

        code = verify.main(["--json", "--skip", "tests"], stand_in(0))
        document = json.loads(capsys.readouterr().out)
        jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))
        assert code == 0
        assert document["ok"] is True

    def test_the_human_report_names_place_rule_and_fix(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = verify.main(["--only", "lint"], stand_in(1, RUFF_JSON))
        out = capsys.readouterr().out
        assert code == 1
        assert "FAIL" in out
        assert "(fix: make lint-fix)" in out
        assert (
            "packages/deepctl-core/src/a.py:3:8  F401  `os` imported but unused" in out
        )
        assert "1 of 1 checks failed: lint" in out

    def test_the_schema_names_every_check(self) -> None:
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        names = schema["$defs"]["check"]["properties"]["name"]["enum"]
        assert names == list(verify.NAMES)

    def test_list_runs_from_a_fresh_interpreter(self) -> None:
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "--list"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        assert [line.split()[0] for line in done.stdout.splitlines()] == list(
            verify.NAMES
        )


class TestSameAsCI:
    """Each check is the command `.github/workflows/test.yml` runs."""

    workflow = WORKFLOW.read_text(encoding="utf-8")
    makefile = MAKEFILE.read_text(encoding="utf-8")

    @pytest.mark.parametrize(
        "name", [c.name for c in verify.CHECKS if c.ci is not None]
    )
    def test_ci_runs_the_same_command(self, name: str) -> None:
        ci = check(name).ci
        runs = re.findall(r"^\s+run: (.+)$", self.workflow, flags=re.MULTILINE)
        assert ci in runs or f"uv run {ci}" in runs, (
            f"test.yml has no step that runs `{ci}`; scripts/verify.py's "
            f"`{name}` check and CI have drifted apart"
        )

    def test_the_tools_get_the_paths_ci_gives_them(self) -> None:
        for name, tool in (("format", "ruff"), ("lint", "ruff"), ("types", "mypy")):
            item = check(name)
            assert item.paths == verify.SOURCES
            assert tool in item.command

    def test_ci_tests_every_package_the_local_run_does(self) -> None:
        # Locally pytest collects `packages/*/tests` (pyproject's testpaths);
        # CI names each directory. A package missing from CI's list is tested
        # here and nowhere that gates a merge.
        (command,) = re.findall(r"uv run pytest (.+)$", self.workflow, re.MULTILINE)
        listed = set(command.split())
        assert "tests" in listed
        missing = sorted(
            f"packages/{path.parent.name}/tests"
            for path in REPO.glob("packages/*/tests")
            if f"packages/{path.parent.name}/tests" not in listed
        )
        assert not missing, f"test.yml's pytest step does not run: {missing}"

    @pytest.mark.parametrize(
        "name", [c.name for c in verify.CHECKS if (c.fix or "").startswith("make ")]
    )
    def test_each_make_fix_is_a_real_target(self, name: str) -> None:
        target = check(name).fix.split()[1]
        assert re.search(rf"^{re.escape(target)}:", self.makefile, re.MULTILINE)

    def test_make_verify_runs_this_script_and_prints_nothing_else(self) -> None:
        # Without the `@`, make echoes the recipe to stdout and
        # `make verify ARGS="--json"` no longer prints one JSON document.
        assert "\n\t@uv run python scripts/verify.py $(ARGS)\n" in self.makefile
        assert (
            "\n\t@uv run python scripts/verify.py --skip tests $(ARGS)\n"
            in self.makefile
        )
