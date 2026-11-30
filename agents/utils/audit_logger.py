"""Append allowlisted execution metadata to a local JSONL audit log."""

import json
import re
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from uuid import uuid4

from .codex_runner import CodexResult, ExecutionError

_DEFAULT_LOG_DIRECTORY = Path(__file__).resolve().parents[2] / "audit" / "local"
_THREAD_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
_SECURITY_FAILURES = {
    "sandbox_denied": re.compile(r"sandbox.{0,80}(?:denied|blocked|violation|restrict)|"
                                 r"operation not permitted"),
    "approval_denied": re.compile(r"approval.{0,80}(?:denied|required|reject|unavailable|disabled)"),
    "permission_denied": re.compile(r"permission denied|access is denied|access denied"),
    "authentication_failed": re.compile(r"authentication failed|required login|please log in|"
                                         r"unauthorized|invalid api key|(?:http|status)\s+401\b"),
}


class AgentIdentity(str, Enum):
    """Agent labels accepted by the audit schema."""

    CODING = "coding"
    REVIEW = "review"
    REPAIR = "repair"


class AuditAction(str, Enum):
    """Action labels accepted by the audit schema."""

    IMPLEMENT_ISSUE = "implement_issue"
    REVIEW_PULL_REQUEST = "review_pull_request"
    REPAIR_FAILURE = "repair_failure"


class CodingStep(str, Enum):
    PREFLIGHT = "preflight"
    ISSUE = "issue"
    WORKSPACE = "workspace"
    CODEX = "codex"
    VALIDATION = "validation"
    BRANCH = "branch"
    COMMIT = "commit"
    PUSH = "push"
    PULL_REQUEST = "pull_request"
    CLEANUP = "cleanup"
    COMPLETE = "complete"


class ReviewStep(str, Enum):
    FETCH = "fetch"
    DIFF = "diff"
    PROMPT = "prompt"
    CODEX = "codex"
    OUTPUT = "output"
    VERIFY = "verify"
    PUBLISH = "publish"
    COMPLETE = "complete"


def _append_codex_metadata(record: dict[str, object], result: CodexResult) -> None:
    for event in result.events:
        if event.get("type") == "thread.started":
            thread_id = event.get("thread_id")
            if isinstance(thread_id, str) and _THREAD_ID.fullmatch(thread_id):
                record["codex_thread_id"] = thread_id
        elif event.get("type") == "turn.completed":
            usage = event.get("usage")
            if isinstance(usage, dict):
                counts = {
                    key: count
                    for key in _TOKEN_FIELDS
                    if type(count := usage.get(key)) is int and 0 <= count <= 2**63 - 1
                }
                if counts:
                    record["token_usage"] = counts


class AuditLogger:
    """Write one sanitized summary per Codex execution."""

    def __init__(self, directory: Path = _DEFAULT_LOG_DIRECTORY) -> None:
        """Use the repository's local audit directory by default."""
        self.path = directory / "executions.jsonl"

    def record_coding_step(
        self, issue_number: int, step: CodingStep, outcome: str, *, dry_run: bool
    ) -> None:
        """Record an orchestration event using only allowlisted values."""
        if type(issue_number) is not int or not 0 < issue_number <= 2**63 - 1:
            raise ValueError("Expected a positive GitHub issue number")
        if (
            not isinstance(step, CodingStep) or type(dry_run) is not bool
            or outcome not in ("succeeded", "failed", "no_changes", "validated")
        ):
            raise ValueError("Unsupported coding audit event")
        self._append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent": AgentIdentity.CODING.value,
            "action": AuditAction.IMPLEMENT_ISSUE.value,
            "issue_number": issue_number,
            "step": step.value,
            "status": outcome,
            "dry_run": dry_run,
        })

    def record_review_step(
        self, issue_number: int, pr_number: int, step: ReviewStep, outcome: str, *, dry_run: bool
    ) -> None:
        """Record allowlisted review stages without review content."""
        if any(type(number) is not int or not 0 < number <= 2**63 - 1 for number in (issue_number, pr_number)):
            raise ValueError("Expected positive GitHub issue and pull request numbers")
        if not isinstance(step, ReviewStep) or type(dry_run) is not bool or outcome not in (
            "succeeded", "failed", "validated"
        ):
            raise ValueError("Unsupported review audit event")
        self._append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent": AgentIdentity.REVIEW.value,
            "action": AuditAction.REVIEW_PULL_REQUEST.value,
            "issue_number": issue_number,
            "pr_number": pr_number,
            "step": step.value,
            "status": outcome,
            "dry_run": dry_run,
        })

    def record_execution(
        self,
        *,
        agent: AgentIdentity,
        issue_number: int,
        action: AuditAction,
        result: CodexResult,
    ) -> str:
        """Append an audit entry and return its generated execution ID."""
        if not isinstance(agent, AgentIdentity) or not isinstance(action, AuditAction):
            raise ValueError("Expected a supported audit agent and action")
        if type(issue_number) is not int or not 0 < issue_number <= 2**63 - 1:
            raise ValueError("Expected a positive GitHub issue number")

        execution_id = str(uuid4())
        status = "failed"
        if ExecutionError.TIMEOUT in result.errors:
            status = "timed_out"
        elif result.succeeded:
            status = "succeeded"

        stderr = result.stderr.lower()
        record: dict[str, object] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "execution_id": execution_id,
            "agent": agent.value,
            "issue_number": issue_number,
            "action": action.value,
            "status": status,
            "errors": [error.value for error in result.errors if isinstance(error, ExecutionError)],
            "security_failures": [
                code for code, pattern in _SECURITY_FAILURES.items() if pattern.search(stderr)
            ],
        }
        _append_codex_metadata(record, result)

        self._append(record)
        return execution_id

    def _append(self, record: dict[str, object]) -> None:
        line = json.dumps(record, separators=(",", ":")) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab") as log:
            log.write(line.encode("utf-8"))
