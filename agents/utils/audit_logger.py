"""Append allowlisted execution metadata to a local JSONL audit log."""

import json
import re
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from uuid import uuid4

from .contracts import Execution, TokenUsage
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
    REVISE_PULL_REQUEST = "revise_pull_request"
    REVIEW_PULL_REQUEST = "review_pull_request"
    REPAIR_FAILURE = "repair_failure"


class CodingStep(str, Enum):
    PREFLIGHT = "preflight"
    ISSUE = "issue"
    FEEDBACK = "feedback"
    CI_RECOVERY = "ci_recovery"
    CHECKOUT = "checkout"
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
    CI = "ci"
    PROMPT = "prompt"
    CODEX = "codex"
    OUTPUT = "output"
    VERIFY = "verify"
    PROVENANCE = "provenance"
    CI_RECHECK = "ci_recheck"
    PUBLISH = "publish"
    COMPLETE = "complete"


def _append_codex_metadata(record: dict[str, object], result: CodexResult) -> None:
    for event in result.events:
        if event.get("type") == "thread.started":
            thread_id = event.get("thread_id")
            if isinstance(thread_id, str) and _THREAD_ID.fullmatch(thread_id):
                record["codex_thread_id"] = thread_id
        elif event.get("type") == "turn.completed":
            record.pop("token_usage", None)
            usage = event.get("usage")
            if isinstance(usage, dict):
                counts = {
                    key: count
                    for key in _TOKEN_FIELDS
                    if type(count := usage.get(key)) is int and 0 <= count <= 2**63 - 1
                }
                if counts:
                    record["token_usage"] = counts


def execution_metadata(result: CodexResult) -> Execution:
    metadata = {}
    _append_codex_metadata(metadata, result)
    return Execution(str(uuid4()), metadata.get("codex_thread_id"), result.duration_seconds,
                     result.exit_code, result.errors, TokenUsage(**metadata.get("token_usage", {})))


class AuditLogger:
    """Write one sanitized summary per Codex execution."""

    def __init__(self, directory: Path = _DEFAULT_LOG_DIRECTORY) -> None:
        """Use the repository's local audit directory by default."""
        self.path = directory / "executions.jsonl"

    def record_coding_step(
        self, issue_number: int, step: CodingStep, outcome: str, *, dry_run: bool,
        revision: dict | None = None,
    ) -> None:
        """Record an orchestration event using only allowlisted values."""
        if type(issue_number) is not int or not 0 < issue_number <= 2**63 - 1:
            raise ValueError("Expected a positive GitHub issue number")
        if (
            not isinstance(step, CodingStep) or type(dry_run) is not bool
            or outcome not in ("succeeded", "failed", "no_changes", "validated")
        ):
            raise ValueError("Unsupported coding audit event")
        metadata = {}
        if revision is not None:
            if type(revision) is not dict:
                raise ValueError("Invalid revision audit metadata")
            for key, value in revision.items():
                if key in ("pr_number", "review_id", "run_id", "run_attempt"):
                    valid = type(value) is int and 0 < value <= 2**63 - 1
                elif key == "revision_attempt_id":
                    valid = isinstance(value, str) and _THREAD_ID.fullmatch(value) is not None
                else:
                    valid = key in ("previous_commit_sha", "resulting_commit_sha", "recovery_base_sha") and (
                        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None
                    )
                if not valid:
                    raise ValueError("Invalid revision audit metadata")
                metadata[key] = value
        self._append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent": AgentIdentity.CODING.value,
            "action": (AuditAction.REVISE_PULL_REQUEST if revision is not None else AuditAction.IMPLEMENT_ISSUE).value,
            "issue_number": issue_number,
            "step": step.value,
            "status": outcome,
            "dry_run": dry_run,
            **metadata,
        })

    def record_review_step(
        self, issue_number: int, pr_number: int, step: ReviewStep, outcome: str, *,
        dry_run: bool, ci: dict | None = None, publication: dict | None = None,
    ) -> None:
        """Record allowlisted review stages without review content."""
        if any(type(number) is not int or not 0 < number <= 2**63 - 1 for number in (issue_number, pr_number)):
            raise ValueError("Expected positive GitHub issue and pull request numbers")
        ci_step = step in (ReviewStep.CI, ReviewStep.CI_RECHECK)
        if not isinstance(step, ReviewStep) or type(dry_run) is not bool or outcome not in (
            ("succeeded", "failed", "pending") if ci_step else ("succeeded", "failed", "validated")
        ):
            raise ValueError("Unsupported review audit event")
        metadata = {}
        if publication is not None:
            if (step != ReviewStep.PUBLISH or dry_run or outcome != "succeeded"
                    or set(publication) != {"review_id", "reviewer_id", "reviewed_sha", "verdict"}
                    or any(type(publication[key]) is not int or not 0 < publication[key] <= 2**63 - 1
                           for key in ("review_id", "reviewer_id"))
                    or not re.fullmatch(r"[0-9a-f]{40}", publication["reviewed_sha"])
                    or publication["verdict"] not in ("APPROVED", "CHANGES_REQUESTED")):
                raise ValueError("Unexpected review publication metadata")
            metadata.update(publication)
        if ci is not None:
            if not ci_step or type(ci) is not dict:
                raise ValueError("Unexpected CI audit metadata")
            for key, value in ci.items():
                if key in ("workflow_id", "run_id", "run_attempt"):
                    valid = type(value) is int and 0 < value <= 2**63 - 1
                else:
                    valid = key in ("pr_head_sha", "expected_tested_sha", "tested_sha") and (
                        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None
                    )
                if not valid:
                    raise ValueError("Unexpected CI audit metadata")
                metadata[key] = value
        self._append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent": AgentIdentity.REVIEW.value,
            "action": AuditAction.REVIEW_PULL_REQUEST.value,
            "issue_number": issue_number,
            "pr_number": pr_number,
            "step": step.value,
            "status": outcome,
            "dry_run": dry_run,
            **metadata,
        })

    def record_execution(
        self,
        *,
        agent: AgentIdentity,
        issue_number: int,
        action: AuditAction,
        result: CodexResult,
        execution_id: str | None = None, attempt_id: str | None = None,
    ) -> str:
        """Append an audit entry and return its generated execution ID."""
        if not isinstance(agent, AgentIdentity) or not isinstance(action, AuditAction):
            raise ValueError("Expected a supported audit agent and action")
        if type(issue_number) is not int or not 0 < issue_number <= 2**63 - 1:
            raise ValueError("Expected a positive GitHub issue number")

        if execution_id is None:
            execution_id = str(uuid4())
        if not _THREAD_ID.fullmatch(execution_id):
            raise ValueError("Invalid execution ID")
        status = "failed"
        if ExecutionError.TIMEOUT in result.errors:
            status = "timed_out"
        elif ExecutionError.CANCELLED in result.errors:
            status = "cancelled"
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
        if attempt_id is not None:
            if not isinstance(attempt_id, str) or not _THREAD_ID.fullmatch(attempt_id):
                raise ValueError("Invalid attempt ID")
            record["attempt_id"] = attempt_id
        _append_codex_metadata(record, result)

        self._append(record)
        return execution_id

    def _append(self, record: dict[str, object]) -> None:
        line = json.dumps(record, separators=(",", ":")) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab") as log:
            log.write(line.encode("utf-8"))
