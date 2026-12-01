"""Collect verified failed-test diagnostics and protect existing test assertions."""

import ast
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .ci_evidence import CiEvidenceError, ci_gate_job, latest_ci_run, read_ci_report, validate_report_identity
from .github_client import GitHubClient, MAX_STEP_LOG_BYTES, PullRequest
from .product_paths import FEATURES, product_root


_FEATURE_STEP = "Run isolated feature tests"
_TEST_STEPS = {
    "Run static website tests": "static",
    "Run Chromium tests": "browser",
    _FEATURE_STEP: "features",
}
_HUMAN = "Human infrastructure intervention is necessary."
_TRACE = re.compile(r'^File "(?:.*?/)?(tests/website/features/[^"]+\.py)", line (\d{1,7})\b')
_DIAGNOSTIC = re.compile(
    r"^(?:FAIL:|ERROR:|Traceback |File \"|Expected\b|Actual\b|Received\b|"
    r"[\w.]*(?:Error|Exception):)"
)
_CREDENTIAL = re.compile(
    r"(?i)https?://\S+|\b(?:gh[pousr]_|github_pat_|sk-)[\w-]+|"
    r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._+/=-]+|"
    r"\b[\w-]*(?:token|password|secret|api[_-]?key)\s*[:=]\s*\S+"
)


@dataclass(frozen=True)
class FailedCI:
    run_id: int
    run_attempt: int
    job_id: int
    artifact_digest: str
    steps: tuple[tuple[str, int], ...]


def verify_failed_ci(github: GitHubClient, pr: PullRequest, audit: dict) -> FailedCI:
    run = latest_ci_run(github, pr, audit)
    if run.get("status") != "completed":
        raise CiEvidenceError("Latest CI run has not completed. Retry after CI finishes.")
    if run.get("conclusion") != "failure":
        raise CiEvidenceError("Latest CI run does not have a failed conclusion.")
    job = ci_gate_job(github, pr, run)
    if job.get("status") != "completed" or job.get("conclusion") != "failure":
        raise CiEvidenceError("CI Gate did not complete with a failed conclusion.")

    entries = job.get("steps")
    if not isinstance(entries, list) or not entries or any(not isinstance(step, dict) for step in entries):
        raise CiEvidenceError(f"CI Gate step evidence is incomplete. {_HUMAN}")
    failed = {}
    seen = set()
    for step in entries:
        name, number = step.get("name"), step.get("number")
        if not isinstance(name, str) or type(number) is not int or number <= 0 or number in seen:
            raise CiEvidenceError(f"CI Gate step metadata is invalid. {_HUMAN}")
        seen.add(number)
        conclusion = step.get("conclusion")
        if step.get("status") != "completed" or conclusion not in ("success", "skipped", "failure"):
            raise CiEvidenceError(f"A CI Gate step did not finish normally. {_HUMAN}")
        if conclusion == "failure":
            if name in _TEST_STEPS and name not in failed:
                failed[name] = number
            elif name != "Write test report":
                raise CiEvidenceError(f"CI Gate failed outside the repairable website test steps. {_HUMAN}")
    if not failed:
        raise CiEvidenceError(f"CI Gate provides no repairable website test failure. {_HUMAN}")

    _, digest, report = read_ci_report(github, run, pr)
    validate_report_identity(report, run, pr)
    expected_suites = {
        "infrastructure": "success",
        **{suite: "failure" if step in failed else "success"
           for step, suite in _TEST_STEPS.items() if suite != "features"},
    }
    feature = report["feature_tests"]
    if (
        report["suites"] != expected_suites
        or report["secret_scan"] != {"outcome": "success", "worktree": "clean", "history": "clean"}
        or (
            feature != {"outcome": "failure", "result": "failure"} if _FEATURE_STEP in failed
            else feature not in ({"outcome": "success", "result": "success"}, {"outcome": "success", "result": "empty"})
        )
    ):
        raise CiEvidenceError(f"CI evidence does not isolate a website test failure. {_HUMAN}")
    return FailedCI(run["id"], run["run_attempt"], job["id"], digest, tuple(sorted(failed.items())))


def failed_test_logs(github: GitHubClient, failure: FailedCI) -> tuple[dict[str, str], dict[str, set[int]]]:
    diagnostics = {}
    assertion_lines: dict[str, set[int]] = {}
    credentials = {
        value for key, value in os.environ.items()
        if len(value) >= 4 and re.search(r"TOKEN|PASSWORD|SECRET|API_KEY|PRIVATE_KEY", key, re.IGNORECASE)
    }
    for step, number in failure.steps:
        raw = github.download_step_log(failure.job_id, number)
        if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_STEP_LOG_BYTES:
            raise CiEvidenceError("Failed CI test logs are missing or oversized.")
        text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", raw.decode("utf-8", errors="replace"))
        lines = []
        for record in text.splitlines():
            line = re.sub(r"^\d{4}-\d{2}-\d{2}T\S+\s*", "", record).strip()
            if not _DIAGNOSTIC.match(line):
                continue
            if step == _FEATURE_STEP and (match := _TRACE.match(line)):
                assertion_lines.setdefault(match[1], set()).add(int(match[2]))
            for value in sorted(credentials, key=len, reverse=True):
                line = line.replace(value, "[redacted]")
            lines.append(_CREDENTIAL.sub("[redacted]", line)[:400])
        if not lines:
            raise CiEvidenceError(f"The failed test step provided no usable diagnostic lines. {_HUMAN}")
        diagnostics[step] = "\n".join(lines[-20:])
    return diagnostics, assertion_lines


def _expectation(call: ast.AST) -> ast.Constant | None:
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
        return None
    receiver, method = call.func.value, call.func.attr
    if isinstance(receiver, ast.Name) and receiver.id == "self" and method == "assertEqual" and len(call.args) >= 2:
        expected = call.args[1]
    elif (
        isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Name) and receiver.func.id == "expect"
        and method in {"to_have_text", "to_have_count", "to_have_value", "to_have_url"} and call.args
    ):
        expected = call.args[0]
    else:
        return None
    return expected if isinstance(expected, ast.Constant) and type(expected.value) in (str, int, float, bool) else None


def protect_feature_tests(before: dict[Path, bytes], after: dict[Path, bytes], assertion_lines: dict[str, set[int]]) -> None:
    """Allow only literal expectation corrections at assertions named by the failed traceback."""
    for path in before.keys() | after.keys():
        name = path.as_posix()
        if product_root(name) != FEATURES or before.get(path) == after.get(path):
            continue
        if path not in before or path not in after or not assertion_lines.get(name):
            raise CiEvidenceError(f"CI recovery cannot add, remove, or rewrite feature coverage. {_HUMAN}")
        try:
            original, updated = ast.parse(before[path]), ast.parse(after[path])
        except (SyntaxError, ValueError):
            raise CiEvidenceError(f"CI recovery proposed an invalid feature test. {_HUMAN}") from None
        corrected = False
        for old, new in zip(ast.walk(original), ast.walk(updated)):
            if getattr(old, "lineno", None) not in assertion_lines[name]:
                continue
            old_value, new_value = _expectation(old), _expectation(new)
            if (old_value is not None and new_value is not None and type(old_value.value) is type(new_value.value)
                    and old_value.value != new_value.value and new_value.value != ""):
                old_value.value = new_value.value
                corrected = True
        if not corrected or ast.dump(original) != ast.dump(updated):
            raise CiEvidenceError(f"CI recovery may only correct literal expectations at failing assertions. {_HUMAN}")
