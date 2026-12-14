"""Exercise the native-dependency CI gate result validator."""

from __future__ import annotations

import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

GATE = Path(__file__).resolve().parents[2] / "tools" / "ci" / "check_required_jobs.py"


def _gate() -> dict[str, Any]:
    return runpy.run_path(str(GATE))


def test_parse_jobs_preserves_hyphenated_names_and_results() -> None:
    parse_jobs = _gate()["parse_jobs"]
    assert parse_jobs(["test:success", "step-types-compat:skipped"]) == {
        "test": "success",
        "step-types-compat": "skipped",
    }


@pytest.mark.parametrize("value", ["missing-result:", ":success", "malformed"])
def test_parse_jobs_rejects_malformed_results(value: str) -> None:
    parse_jobs = _gate()["parse_jobs"]
    with pytest.raises(ValueError, match="must use job-name:result"):
        parse_jobs([value])


def test_parse_jobs_rejects_duplicate_names() -> None:
    parse_jobs = _gate()["parse_jobs"]
    with pytest.raises(ValueError, match="duplicate job name"):
        parse_jobs(["test:success", "test:failure"])


def test_validate_jobs_accepts_success_and_explicitly_skippable_job() -> None:
    validate_jobs = _gate()["validate_jobs"]
    assert validate_jobs(
        {"test": "success", "optional": "skipped"}, skippable={"optional"}
    ) == []


@pytest.mark.parametrize("result", ["skipped", "failure", "cancelled", "pending", "neutral"])
def test_validate_jobs_rejects_unsuccessful_results(result: str) -> None:
    validate_jobs = _gate()["validate_jobs"]
    errors = validate_jobs({"test": result})
    assert len(errors) == 1
    assert "test" in errors[0]
    assert result in errors[0]


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        (["--allow-skipped", "compat", "test:success", "compat:skipped"], 0),
        (["test:success", "compat:skipped"], 1),
        (["test:success", "compat:failure"], 1),
        (["test:success", "test:success"], 1),
        (["--allow-skipped", "missing", "test:success"], 1),
    ],
)
def test_gate_cli_reports_the_composite_result(results: list[str], expected: int) -> None:
    process = subprocess.run(
        [sys.executable, str(GATE), *results],
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == expected, process.stdout + process.stderr
