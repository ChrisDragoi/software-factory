"""Verify the current pull request's CI run and its versioned evidence artifact."""

import hashlib
import io
import json
import re
import stat
import zipfile
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone

from .github_client import GitHubClient, GitHubResponseError, MAX_ARTIFACT_BYTES, PullRequest


_WORKFLOW = ".github/workflows/ci.yml"
_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_REPORT_SIZE = 16 * 1024
_SUITES = {"infrastructure": "success", "static": "success", "browser": "success"}
_SECRET_SCAN = {"outcome": "success", "worktree": "clean", "history": "clean"}
_PENDING = {"queued", "requested", "waiting", "pending", "in_progress"}


class CiEvidenceError(RuntimeError):
    """A fixed, safe explanation of why CI evidence could not be accepted."""

    def __init__(self, message: str, *, pending: bool = False) -> None:
        super().__init__(message)
        self.pending = pending


@dataclass(frozen=True)
class CiEvidence:
    workflow_id: int
    run_id: int
    run_attempt: int
    job_id: int
    artifact_id: int
    digest: str
    pr_head_sha: str
    tested_sha: str
    feature_result: str

    def summary(self) -> dict:
        return {
            "schema_version": 1,
            "event": "pull_request",
            "workflow_id": self.workflow_id,
            "run_id": self.run_id,
            "run_attempt": self.run_attempt,
            "pr_head_sha": self.pr_head_sha,
            "tested_sha": self.tested_sha,
            "suites": _SUITES,
            "feature_tests": {"outcome": "success", "result": self.feature_result},
            "secret_scan": _SECRET_SCAN,
        }


def _id(value) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def _sha(value) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _object(value) -> dict:
    if not isinstance(value, dict):
        raise GitHubResponseError("Invalid GitHub Actions metadata")
    return value


def _repo_id(value) -> int | None:
    return value.get("id") if isinstance(value, dict) and _id(value.get("id")) else None


def _in_scope(run: dict, workflow_id: int, pr: PullRequest, repository: str) -> bool:
    repo = run.get("repository")
    return (
        run.get("event") == "pull_request"
        and type(run.get("workflow_id")) is int and run["workflow_id"] == workflow_id
        and run.get("path") == _WORKFLOW
        and _repo_id(repo) == pr.base_repository_id
        and isinstance(repo.get("full_name"), str) and repo["full_name"].casefold() == repository.casefold()
        and _repo_id(run.get("head_repository")) == pr.head_repository_id
        and run.get("head_sha") in (pr.head_sha, pr.merge_commit_sha)
    )


def _associations(run: dict, pr: PullRequest) -> list:
    links = run.get("pull_requests")
    if not isinstance(links, list) or any(not _id(_object(link).get("number")) for link in links):
        raise CiEvidenceError("GitHub did not provide a valid CI pull request association.")
    return [link for link in links if link["number"] == pr.number]


def _verify_association(run: dict, pr: PullRequest) -> None:
    links = _associations(run, pr)
    if len(links) != 1:
        raise CiEvidenceError("GitHub did not uniquely associate the latest CI run with this pull request.")
    head = _object(links[0].get("head"))
    base = _object(links[0].get("base"))
    if (
        head.get("sha") != pr.head_sha or head.get("ref") != pr.head_branch
        or base.get("ref") != pr.base_branch
        or _repo_id(head.get("repo")) != pr.head_repository_id
        or _repo_id(base.get("repo")) != pr.base_repository_id
    ):
        raise CiEvidenceError("CI pull request association does not match the current head and base.")


def _require_success(item: dict, label: str) -> None:
    status = item.get("status")
    if isinstance(status, str) and status in _PENDING:
        raise CiEvidenceError(f"{label} is still running. Retry after CI finishes.", pending=True)
    if status != "completed" or item.get("conclusion") != "success":
        raise CiEvidenceError(f"{label} did not complete successfully.")


def _unique_pairs(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _read_report(raw: bytes) -> dict:
    try:
        if not isinstance(raw, bytes) or len(raw) > MAX_ARTIFACT_BYTES:
            raise ValueError("Invalid archive size")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) != 1:
                raise ValueError("Expected one CI report")
            member = members[0]
            if (
                member.orig_filename != "ci-test-report.json"
                or not 0 < member.file_size <= _REPORT_SIZE
                or member.flag_bits & 1
                or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG)
            ):
                raise ValueError("Invalid CI report archive member")
            with archive.open(member) as report:
                data = report.read(_REPORT_SIZE + 1)
        if len(data) != member.file_size:
            raise ValueError("Invalid CI report length")
        parsed = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs)
        if type(parsed) is dict:
            return parsed
    except (ValueError, zipfile.BadZipFile, zlib.error, OSError, EOFError, RuntimeError, RecursionError):
        pass
    raise CiEvidenceError("CI evidence archive or JSON report is malformed or oversized.")


def validate_report_identity(report: dict, run: dict, pr: PullRequest) -> None:
    fields = {
        "schema_version", "event", "run_id", "run_attempt", "pr_head_sha", "tested_sha",
        "suites", "feature_tests", "secret_scan",
    }
    if (
        report.keys() != fields
        or type(report["schema_version"]) is not int or report["schema_version"] != 1
        or report["event"] != "pull_request"
        or not _id(report["run_id"]) or report["run_id"] != run["id"]
        or not _id(report["run_attempt"]) or report["run_attempt"] != run["run_attempt"]
        or report["pr_head_sha"] != pr.head_sha or report["tested_sha"] != pr.merge_commit_sha
    ):
        raise CiEvidenceError("CI evidence schema, run attempt, or commit identities do not match.")


def _validate_report(report: dict, run: dict, pr: PullRequest, website_changed: bool) -> str:
    validate_report_identity(report, run, pr)
    if report["suites"] != _SUITES:
        raise CiEvidenceError("CI evidence does not show all mandatory suites passing.")
    feature = report["feature_tests"]
    if (
        type(feature) is not dict or feature.keys() != {"outcome", "result"}
        or feature["outcome"] != "success" or feature["result"] not in ("success", "empty")
        or (website_changed and feature["result"] != "success")
    ):
        raise CiEvidenceError("CI evidence does not show the required feature tests passing.")
    if report["secret_scan"] != _SECRET_SCAN:
        raise CiEvidenceError("CI evidence does not show clean worktree and history secret scans.")
    return feature["result"]


def _artifact(github: GitHubClient, run: dict, pr: PullRequest) -> tuple[int, str, bytes]:
    name = f"ci-test-report-{pr.head_sha}"
    artifacts = [
        item for value in github.list_run_artifacts(run["id"], name)
        if (item := _object(value)).get("name") == name
    ]
    if len(artifacts) != 1:
        raise CiEvidenceError("The latest CI run is missing a unique evidence artifact.")
    artifact = artifacts[0]
    try:
        expires = datetime.fromisoformat(artifact["expires_at"])
        expired = expires.tzinfo is None or expires <= datetime.now(timezone.utc)
    except (KeyError, ValueError, TypeError):
        expired = True
    if artifact.get("expired") is not False or expired:
        raise CiEvidenceError("The latest CI evidence artifact has expired or has invalid expiry metadata.")
    artifact_id = artifact.get("id")
    digest = artifact.get("digest")
    size = artifact.get("size_in_bytes")
    if not _id(artifact_id) or not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise CiEvidenceError("CI artifact identity or integrity metadata is invalid.")
    if not _id(size) or size > MAX_ARTIFACT_BYTES:
        raise CiEvidenceError("CI artifact is empty or oversized.")
    linkage = artifact.get("workflow_run")
    if linkage is not None:
        link = _object(linkage)
        if (
            not all(_id(link.get(key)) for key in ("id", "repository_id", "head_repository_id"))
            or link["id"] != run["id"] or link["repository_id"] != pr.base_repository_id
            or link["head_repository_id"] != pr.head_repository_id
            or link.get("head_sha") not in (pr.head_sha, pr.merge_commit_sha)
        ):
            raise CiEvidenceError("CI artifact metadata does not match the selected run.")
    raw = github.download_artifact(artifact_id)
    if not isinstance(raw, bytes) or len(raw) != size or digest != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise CiEvidenceError("CI artifact bytes do not match GitHub's integrity metadata.")
    return artifact_id, digest, raw


def latest_ci_run(github: GitHubClient, pr: PullRequest, audit: dict) -> dict:
    """Select the latest applicable run, regardless of its status or conclusion."""
    audit["pr_head_sha"] = pr.head_sha
    if not _sha(pr.merge_commit_sha):
        raise CiEvidenceError("GitHub has no current PR merge commit. Retry once CI can test the merge.", pending=True)
    audit["expected_tested_sha"] = pr.merge_commit_sha
    if not _id(pr.base_repository_id) or not _id(pr.head_repository_id):
        raise CiEvidenceError("GitHub pull request repository identities are unavailable.")
    workflow = _object(github.get_workflow("ci.yml"))
    workflow_id = workflow.get("id")
    if not _id(workflow_id) or workflow.get("path") != _WORKFLOW or workflow.get("state") != "active":
        raise CiEvidenceError("The trusted CI workflow could not be identified as active.")
    audit["workflow_id"] = workflow_id

    # GitHub's Actions metadata and the checkout SHA can refer to different commits.
    candidates = {}
    for sha in dict.fromkeys((pr.head_sha, pr.merge_commit_sha)):
        for value in github.list_workflow_runs(workflow_id, sha):
            run = _object(value)
            if not _in_scope(run, workflow_id, pr, github.repository):
                continue
            links = _associations(run, pr)
            if run["pull_requests"] and not links:
                continue
            if not all(_id(run.get(key)) for key in ("id", "run_number", "run_attempt")):
                raise CiEvidenceError("Latest CI run metadata is incomplete.")
            previous = candidates.setdefault(run["run_number"], run)
            if any(previous.get(key) != run.get(key) for key in ("id", "run_attempt", "status", "conclusion")):
                raise CiEvidenceError("GitHub returned inconsistent CI run metadata. Retry verification.")
    if not candidates:
        raise CiEvidenceError("No trusted pull request CI run exists for the current head. Retry once CI starts.", pending=True)
    latest = candidates[max(candidates)]
    audit.update(run_id=latest["id"], run_attempt=latest["run_attempt"])
    run = _object(github.get_workflow_run(latest["id"]))
    if (
        not _in_scope(run, workflow_id, pr, github.repository)
        or not all(_id(run.get(key)) and run[key] == latest[key] for key in ("id", "run_number", "run_attempt"))
    ):
        raise CiEvidenceError("The latest CI run or attempt changed. Retry verification.")
    return run


def ci_gate_job(github: GitHubClient, pr: PullRequest, run: dict) -> dict:
    _verify_association(run, pr)
    jobs = [
        item for value in github.list_workflow_jobs(run["id"], run["run_attempt"])
        if (item := _object(value)).get("name") == "CI Gate"
    ]
    if len(jobs) != 1:
        raise CiEvidenceError("The latest CI attempt is missing a unique CI Gate job.")
    job = jobs[0]
    if (
        not _id(job.get("id")) or not _id(job.get("run_id")) or job["run_id"] != run["id"]
        or job.get("head_sha") not in (pr.head_sha, pr.merge_commit_sha)
        or ("run_attempt" in job and (not _id(job["run_attempt"]) or job["run_attempt"] != run["run_attempt"]))
    ):
        raise CiEvidenceError("CI Gate job metadata does not match the selected run and attempt.")
    return job


def read_ci_report(github: GitHubClient, run: dict, pr: PullRequest) -> tuple[int, str, dict]:
    artifact_id, digest, raw = _artifact(github, run, pr)
    return artifact_id, digest, _read_report(raw)


def verify_ci(github: GitHubClient, pr: PullRequest, *, website_changed: bool, audit: dict) -> CiEvidence:
    """Verify fresh run metadata and artifact bytes, recording only validated identifiers."""
    run = latest_ci_run(github, pr, audit)
    _require_success(run, "Latest CI run")
    job = ci_gate_job(github, pr, run)
    _require_success(job, "CI Gate")
    artifact_id, digest, report = read_ci_report(github, run, pr)
    feature_result = _validate_report(report, run, pr, website_changed)
    audit["tested_sha"] = pr.merge_commit_sha
    return CiEvidence(run["workflow_id"], run["id"], run["run_attempt"], job["id"], artifact_id, digest,
                      pr.head_sha, pr.merge_commit_sha, feature_result)
