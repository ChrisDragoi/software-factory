"""Immutable agent inputs and outcomes. Only trusted Python assigns publication status."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from enum import StrEnum
from uuid import UUID, uuid4

from .ci_evidence import CiEvidence, CiEvidenceError
from .ci_recovery import FailedCI
from .codex_runner import CodexResult, ExecutionError
from .github_client import (
    GitHubClient, GitHubError, GitHubNetworkError, GitHubRateLimitError, Issue, PullRequest,
)
from .review_provenance import ProvenanceError


class FailureCode(StrEnum):
    POLICY = "policy"
    VALIDATION = "validation"
    STALE = "stale"
    TRANSIENT_READ = "transient_read"
    CI_PENDING = "ci_pending"
    CI_EVIDENCE = "ci_evidence"
    PROVENANCE = "provenance"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    REMOTE_UNKNOWN = "remote_unknown"
    INFRASTRUCTURE = "infrastructure"
    AUDIT = "audit"
    EXECUTION = "execution"


class Effect(StrEnum):
    NONE = "none"
    LOCAL_ONLY = "local_only"
    REMOTE_UNKNOWN = "remote_unknown"
    REMOTE_CONFIRMED = "remote_confirmed"


@dataclass(frozen=True)
class Failure:
    code: FailureCode
    stage: str


class AgentError(RuntimeError):
    def __init__(self, message: str, code: FailureCode = FailureCode.POLICY):
        super().__init__(message)
        self.code = code


def classify(error: Exception, effect: Effect, default: FailureCode) -> FailureCode:
    if effect == Effect.REMOTE_UNKNOWN:
        return FailureCode.REMOTE_UNKNOWN
    if isinstance(error, AgentError):
        return error.code
    if isinstance(error, ProvenanceError):
        return FailureCode.PROVENANCE
    if isinstance(error, CiEvidenceError):
        return FailureCode.CI_PENDING if error.pending else FailureCode.CI_EVIDENCE
    if isinstance(error, (GitHubRateLimitError, GitHubNetworkError)):
        return FailureCode.TRANSIENT_READ
    if isinstance(error, GitHubError):
        if error.status in (408, 500, 502, 503, 504):
            return FailureCode.TRANSIENT_READ
        return FailureCode.INFRASTRUCTURE
    if isinstance(error, TimeoutError):
        return FailureCode.TIMEOUT
    if isinstance(error, OSError):
        return FailureCode.INFRASTRUCTURE
    return default


def execution_failure(result: CodexResult) -> FailureCode:
    if ExecutionError.TIMEOUT in result.errors:
        return FailureCode.TIMEOUT
    if ExecutionError.CANCELLED in result.errors:
        return FailureCode.CANCELLED
    return FailureCode.EXECUTION


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_output_tokens: int | None = None

    @property
    def complete(self) -> bool:
        return None not in (self.input_tokens, self.cached_input_tokens,
                            self.output_tokens, self.reasoning_output_tokens)


@dataclass(frozen=True)
class Execution:
    execution_id: str
    thread_id: str | None
    duration_seconds: float
    exit_code: int | None
    errors: tuple[ExecutionError, ...]
    usage: TokenUsage


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def positive(value: int) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def valid_sha(value: str | None) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


@dataclass(frozen=True)
class IssueIdentity:
    repository: str
    repository_id: int
    number: int
    contract_digest: str

    @classmethod
    def from_issue(cls, repository: str, repository_id: int, issue: Issue) -> "IssueIdentity":
        if not positive(repository_id) or not positive(issue.number) or issue.state != "open":
            raise AgentError("Expected an open issue and valid repository identity", FailureCode.STALE)
        return cls(repository.casefold(), repository_id, issue.number,
                   digest(json.dumps([issue.title, issue.body], ensure_ascii=False)))


@dataclass(frozen=True)
class Candidate:
    issue: IssueIdentity
    pr_number: int
    branch: str
    head_sha: str
    base_sha: str | None
    merge_sha: str | None

    @classmethod
    def from_pr(cls, issue: IssueIdentity, pr: PullRequest) -> "Candidate":
        # The same-repository invariant also binds the head repository ID.
        if (
            not positive(pr.number) or pr.state != "open" or pr.base_branch != "main"
            or not positive(pr.base_repository_id) or not positive(pr.head_repository_id)
            or pr.base_repository_id != issue.repository_id or pr.head_repository_id != issue.repository_id
            or (pr.base_repository or "").casefold() != issue.repository
            or (pr.head_repository or "").casefold() != issue.repository
            or not valid_sha(pr.head_sha)
            or (pr.base_sha is not None and not valid_sha(pr.base_sha))
            or (pr.merge_commit_sha is not None and not valid_sha(pr.merge_commit_sha))
        ):
            raise AgentError("Expected an open same-repository pull request targeting main", FailureCode.STALE)
        if (
            not re.fullmatch(rf"coding/issue-{issue.number}-[0-9a-f]{{32}}", pr.head_branch)
            or (pr.body or "").split("\n", 1)[0].strip() != f"Closes #{issue.number}"
        ):
            raise AgentError("The pull request is not associated with the assigned issue")
        return cls(issue, pr.number, pr.head_branch, pr.head_sha, pr.base_sha, pr.merge_commit_sha)


@dataclass(frozen=True)
class InitialRequest:
    issue: IssueIdentity
    base_sha: str
    attempt_id: UUID = field(default_factory=uuid4)
    dry_run: bool = False


@dataclass(frozen=True)
class ReviewFeedback:
    review_id: int
    bot_id: int
    body_digest: str

    def __post_init__(self):
        if (not positive(self.review_id) or not positive(self.bot_id)
                or not re.fullmatch(r"[0-9a-f]{64}", self.body_digest)):
            raise ValueError("Expected a valid review identity and SHA-256 body digest")


@dataclass(frozen=True)
class RevisionRequest:
    candidate: Candidate
    authority: ReviewFeedback | FailedCI
    attempt_id: UUID = field(default_factory=uuid4)
    dry_run: bool = False


@dataclass(frozen=True)
class ReviewRequest:
    candidate: Candidate
    bot_id: int
    evidence: CiEvidence | None = None
    attempt_id: UUID = field(default_factory=uuid4)
    dry_run: bool = False


def check_issue(github: GitHubClient, identity: IssueIdentity) -> None:
    current = IssueIdentity.from_issue(github.repository, identity.repository_id,
                                       github.get_issue(identity.number))
    if current != identity:
        raise AgentError("The assigned issue changed during execution", FailureCode.STALE)


def check_candidate(identity: IssueIdentity, pr: PullRequest, expected: Candidate) -> None:
    if Candidate.from_pr(identity, pr) != expected:
        raise AgentError("The pull request candidate changed", FailureCode.STALE)


def check_request(attempt_id: UUID, dry_run: bool) -> None:
    if not isinstance(attempt_id, UUID) or type(dry_run) is not bool:
        raise ValueError("Expected a UUID attempt and boolean dry-run flag")
