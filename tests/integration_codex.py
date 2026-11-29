"""Run an opt-in live Codex and audit log integration check."""

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMPT = "Reply with AUDIT_TEST_OK. Do not execute any commands."
EXPECTED_REPLY = "AUDIT_TEST_OK"
SYNTHETIC_ISSUE = 990001


def _report(label: str, passed: bool) -> bool:
    print(f"{'PASS' if passed else 'FAIL'} {label}", flush=True)
    return passed


def _is_utc_timestamp(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() == timedelta(0)
    except ValueError:
        return False


def main() -> int:
    """Run the live request, verify the persisted audit record, and report status."""
    # Direct script execution puts tests/ on sys.path. Use the local project modules.
    sys.path.insert(0, str(REPO_ROOT))
    from agents.utils.audit_logger import AgentIdentity, AuditAction, AuditLogger
    from agents.utils.codex_runner import ExecutionError, run_codex

    print("Running live Codex integration check (60-second timeout).", flush=True)
    result = run_codex(PROMPT, cwd=REPO_ROOT, sandbox="read-only", timeout_seconds=60)
    errors = ", ".join(error.value for error in result.errors) or "none"
    checks = [_report(
        f"Codex execution (exit code {result.exit_code}, errors: {errors})",
        result.succeeded,
    )]

    response = ""
    for event in result.events:
        item = event.get("item")
        if event.get("type") != "item.completed" or not isinstance(item, dict):
            continue
        text = item.get("text")
        if item.get("type") == "agent_message" and isinstance(text, str):
            response = text
    checks.append(_report(f"Final agent response contains {EXPECTED_REPLY}", response.strip() == EXPECTED_REPLY))

    agent = AgentIdentity.CODING
    directory = REPO_ROOT / "audit" / "local" / f"integration-{uuid4()}"
    logger = AuditLogger(directory)
    try:
        execution_id = logger.record_execution(
            agent=agent,
            issue_number=SYNTHETIC_ISSUE,
            action=AuditAction.IMPLEMENT_ISSUE,
            result=result,
        )
        record = json.loads(logger.path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _report("Write and read the audit JSONL record", False)
        return 1

    if not _report("Audit file contains one JSON record", isinstance(record, dict)):
        return 1
    print(f"Audit file: {logger.path.relative_to(REPO_ROOT)}")

    expected_status = "succeeded" if result.succeeded else "failed"
    if ExecutionError.TIMEOUT in result.errors:
        expected_status = "timed_out"

    checks.extend([
        _report("Audit execution ID matches the generated UUID",
                record.get("execution_id") == execution_id and UUID(execution_id).version == 4),
        _report("Audit timestamp has a UTC offset", _is_utc_timestamp(record.get("timestamp"))),
        _report("Audit agent identity matches", record.get("agent") == agent.value),
        _report("Audit synthetic issue number matches", record.get("issue_number") == SYNTHETIC_ISSUE),
        _report("Audit execution status matches", record.get("status") == expected_status),
    ])
    return 0 if all(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
