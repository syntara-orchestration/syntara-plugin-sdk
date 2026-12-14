"""Tests for the compatibility workflow and the CI gate."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"
COMPAT = WORKFLOWS / "step-types-compat.yml"
RESOLVER = r"/^  STEP_TYPES_REF: /{s/.*'\([^']*\)'.*/\1/p;q;}"


def test_the_base_pin_resolver_reads_the_declaration_not_itself() -> None:
    text = COMPAT.read_text(encoding="utf-8")
    assert 'sed -n "' + RESOLVER + '"' in text
    extracted = subprocess.run(
        ["sed", "-n", RESOLVER, str(COMPAT)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    declared = re.search(r"^  STEP_TYPES_REF: .*'([^'\n]+)'", text, re.MULTILINE)
    assert declared
    assert extracted == declared.group(1)


def test_ci_calls_grouped_compatibility_workflow_with_a_final_gate() -> None:
    ci = yaml.safe_load(CI.read_text(encoding="utf-8"))
    call = ci["jobs"]["step-types-compat"]
    assert call["uses"] == "$/.github/workflows/step-types-compat.yml"
    assert call["with"]["step_types_ref"] == "${{ inputs.step_types_ref || '' }}"
    assert call["with"]["report_only"] == "${{ inputs.report_only || false }}"
    workflow = yaml.safe_load(COMPAT.read_text(encoding="utf-8"))
    job = workflow["jobs"]["step-types-compat"]
    assert "matrix" not in job.get("strategy", {})
    assert job["steps"][-1]["name"] == "compat-report"
    compat = next(step for step in job["steps"] if step.get("id") == "compat")
    assert compat["env"]["PLUGINS"] == "${{ steps.discover.outputs.plugins }}"
    assert '--plugins "$PLUGINS"' in compat["run"]
    assert job["steps"][-1]["env"]["COMPAT"] == "${{ steps.compat.outcome }}"
    assert not any(step.get("id") == "compat-other" for step in job["steps"])


def test_new_pr_events_cancel_the_entire_older_run() -> None:
    ci = yaml.safe_load(CI.read_text(encoding="utf-8"))
    concurrency = ci["concurrency"]
    assert "github.event.pull_request.number" in concurrency["group"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


def test_candidate_runs_despite_baseline_or_tooling_failure() -> None:
    workflow = yaml.safe_load(COMPAT.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["step-types-compat"]["steps"]
    by_id = {step["id"]: step for step in steps if "id" in step}
    for name in (
        "tooling",
        "baseline-check",
        "base-checkout",
        "base-pin",
        "base-step-types",
        "baseline-recompute",
    ):
        assert by_id[name]["continue-on-error"] is True
    assert "!cancelled()" in by_id["compat"]["if"]
    assert "steps.discover.outcome == 'success'" in by_id["compat"]["if"]
    assert "steps.candidate-wheels.outcome == 'success'" in by_id["compat"]["if"]


@pytest.mark.parametrize(
    ("candidate", "tooling", "label", "expected"),
    [
        ("pass", "success", "false", 0),
        ("fail", "success", "false", 1),
        ("fail", "success", "true", 0),
        ("pass", "failure", "true", 1),
    ],
)
def test_report_handles_failed_recompute_and_partial_baseline(
    tmp_path: Path, candidate: str, tooling: str, label: str, expected: int
) -> None:
    workflow = yaml.safe_load(COMPAT.read_text(encoding="utf-8"))
    final = workflow["jobs"]["step-types-compat"]["steps"][-1]
    (tmp_path / "sdk").symlink_to(WORKFLOWS.parents[1], target_is_directory=True)
    reports = tmp_path / "reports"
    reports.mkdir()
    failure = {
        "stage": "validate",
        "index": 3,
        "category": "misconfiguration",
        "confidence": "deterministic",
        "rule_id": "MC001",
        "facts": {"label": "build", "keys": ["workload"]},
    }
    document = {
        "schema": 1,
        "plugin": "http-request",
        "result": candidate,
        "mode": "enforcing",
        "pin": {"sha": "a" * 40},
        "failure": failure if candidate == "fail" else None,
        "failures": [failure] if candidate == "fail" else [],
    }
    (reports / "http-request.json").write_text(json.dumps(document))
    # A failed recomputation may leave partial reports: they cannot excuse the candidate.
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    (baseline / "http-request.json").write_text(json.dumps(document))
    env = os.environ | {
        "PLUGINS": '["http-request"]',
        "CHANGES": "success",
        "RUN_COMPAT": "true",
        "DISCOVER": "success",
        "TOOLING": tooling,
        "COMPAT": "success",
        "UPLOAD": "success",
        "LABEL_OUTCOME": "success",
        "LABEL_PRESENT": label,
        "BASE_SHA": "b" * 40,
        "BASE_RUN_ID": "",
        "BASE_AVAILABLE": "false",
        "BASE_RECOMPUTE": "failure",
        "EVENT_NAME": "pull_request",
    }
    env.pop("GITHUB_STEP_SUMMARY", None)
    process = subprocess.run(
        ["bash", "-e", "-c", final["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == expected, process.stdout + process.stderr
    assert "preparing the devel baseline failed" in process.stdout


def test_grouped_tooling_sync_never_builds_dependencies() -> None:
    workflow = yaml.safe_load(COMPAT.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["step-types-compat"]["steps"]
    tooling = next(step for step in steps if step.get("id") == "tooling")
    assert "uv sync --locked --all-groups --no-build --no-install-workspace" in tooling["run"]
    assert "uv pip install --no-deps --no-build" in tooling["run"]


def test_required_checks_gate_covers_every_job_with_native_dependencies() -> None:
    workflow = yaml.safe_load(CI.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    gate = jobs["required-checks"]
    expected = set(jobs) - {"required-checks"}
    assert set(gate["needs"]) == expected
    assert gate["if"] == "always()"
    command = gate["steps"][-1]["run"]
    assert command.startswith("python3 tools/ci/check_required_jobs.py")
    assert "--allow-skipped shared-checks-gate" in command
    for job in expected:
        assert f'"{job}:${{{{ needs.{job}.result }}}}"' in command

    shared_gate = jobs["shared-checks-gate"]["steps"][0]["with"]["script"]
    assert "check.conclusion === 'success'" in shared_gate
    assert "neutral" not in shared_gate
    assert "skipped" not in shared_gate


def test_snyk_checks_run_as_reusable_ci_jobs_only() -> None:
    workflow = yaml.safe_load(CI.read_text(encoding="utf-8"))
    for job, filename in (("snyk-sast", "sast-snyk.yml"), ("snyk-sca", "sca-snyk.yml")):
        assert workflow["jobs"][job]["uses"] == f"$/.github/workflows/{filename}"
        called = yaml.safe_load((WORKFLOWS / filename).read_text(encoding="utf-8"))
        triggers = called[True]
        assert "workflow_call" in triggers
        assert "pull_request" not in triggers


def _run_snyk_comparison(
    tmp_path: Path,
    *,
    workflow_name: str,
    job_name: str,
    base_name: str,
    scan_name: str,
    base: dict[str, object] | None,
    scan: dict[str, object] | None,
) -> subprocess.CompletedProcess[str]:
    workflow = yaml.safe_load((WORKFLOWS / workflow_name).read_text(encoding="utf-8"))
    script = next(
        step["run"]
        for step in workflow["jobs"][job_name]["steps"]
        if step.get("name") == "Compare and filter vulnerabilities"
    )
    if base is not None:
        (tmp_path / base_name).write_text(json.dumps(base), encoding="utf-8")
    if scan is not None:
        (tmp_path / scan_name).write_text(json.dumps(scan), encoding="utf-8")
    return subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )


def _sast_finding(
    *,
    rule_id: str = "python/sql-injection",
    uri: str = "src/example.py",
    start_line: int = 10,
    start_column: int = 2,
    end_line: int = 10,
    end_column: int = 12,
    fingerprint: str = "stable-fingerprint",
) -> dict[str, object]:
    return {
        "ruleId": rule_id,
        "level": "error",
        "message": {"text": "unsafe query"},
        "partialFingerprints": {"primaryLocationLineHash": fingerprint},
        "locations": [
            {
                "physicalLocation": {
                    "artifactLocation": {"uri": uri},
                    "region": {
                        "startLine": start_line,
                        "startColumn": start_column,
                        "endLine": end_line,
                        "endColumn": end_column,
                    },
                }
            }
        ],
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"rule_id": "python/command-injection"},
        {"uri": "src/other.py"},
        {"start_line": 11},
        {"start_column": 3},
        {"end_line": 11},
        {"end_column": 13},
        {"fingerprint": "different-fingerprint"},
    ],
)
def test_sast_comparison_uses_each_identity_field(
    tmp_path: Path, overrides: dict[str, object]
) -> None:
    process = _run_snyk_comparison(
        tmp_path,
        workflow_name="sast-snyk.yml",
        job_name="snyk-sast",
        base_name="snyk-base-code.json",
        scan_name="snyk-scan-code.json",
        base={"runs": [{"results": [_sast_finding()]}]},
        scan={"runs": [{"results": [_sast_finding(**overrides)]}]},
    )
    expected = 1 if overrides else 0
    assert process.returncode == expected, process.stdout + process.stderr
    assert ("NEW HIGH/CRITICAL" in process.stdout) is bool(overrides)


def _sca_finding(
    *,
    vulnerability_id: str = "SNYK-PYTHON-EXAMPLE-1",
    package: str = "example",
    version: str = "1.0.0",
    dependency_path: list[str] | None = None,
) -> dict[str, object]:
    return {
        "id": vulnerability_id,
        "packageName": package,
        "version": version,
        "from": dependency_path or ["root", "example@1.0.0"],
        "severity": "high",
        "title": "example vulnerability",
        "upgradePath": [],
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"vulnerability_id": "SNYK-PYTHON-EXAMPLE-2"},
        {"package": "other-package"},
        {"version": "2.0.0"},
        {"dependency_path": ["root", "transitive", "example@1.0.0"]},
    ],
)
def test_sca_comparison_uses_each_identity_field(
    tmp_path: Path, overrides: dict[str, object]
) -> None:
    process = _run_snyk_comparison(
        tmp_path,
        workflow_name="sca-snyk.yml",
        job_name="snyk-sca-python",
        base_name="snyk-base-python.json",
        scan_name="snyk-scan-python.json",
        base={"vulnerabilities": [_sca_finding()]},
        scan={"vulnerabilities": [_sca_finding(**overrides)]},
    )
    expected = 1 if overrides else 0
    assert process.returncode == expected, process.stdout + process.stderr
    assert ("NEW HIGH/CRITICAL" in process.stdout) is bool(overrides)


@pytest.mark.parametrize(
    ("workflow_name", "job_name", "base_name", "scan_name", "valid_base"),
    [
        (
            "sast-snyk.yml",
            "snyk-sast",
            "snyk-base-code.json",
            "snyk-scan-code.json",
            {"runs": [{"results": []}]},
        ),
        (
            "sca-snyk.yml",
            "snyk-sca-python",
            "snyk-base-python.json",
            "snyk-scan-python.json",
            {"vulnerabilities": []},
        ),
    ],
)
def test_snyk_comparison_fails_closed_for_missing_or_invalid_scan(
    tmp_path: Path,
    workflow_name: str,
    job_name: str,
    base_name: str,
    scan_name: str,
    valid_base: dict[str, object],
) -> None:
    missing = _run_snyk_comparison(
        tmp_path,
        workflow_name=workflow_name,
        job_name=job_name,
        base_name=base_name,
        scan_name=scan_name,
        base=valid_base,
        scan=None,
    )
    assert missing.returncode != 0

    invalid = _run_snyk_comparison(
        tmp_path,
        workflow_name=workflow_name,
        job_name=job_name,
        base_name=base_name,
        scan_name=scan_name,
        base=valid_base,
        scan={"unexpected": []},
    )
    assert invalid.returncode != 0
