"""GitHub REST access for the trusted Python orchestrator."""

import json
import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

_API = "https://api.github.com"
_REPOSITORY = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]{1,100}")
_SHA = re.compile(r"[0-9a-fA-F]{40}")
_VERDICTS = {"APPROVE", "REQUEST_CHANGES", "COMMENT"}
_NEXT_LINK = re.compile(r'<[^>]*>\s*;\s*rel="next"')
_MAX_ACTIONS_JSON = 4 * 1024 * 1024
MAX_ARTIFACT_BYTES = 256 * 1024
MAX_STEP_LOG_BYTES = 64 * 1024


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str | None
    state: str
    labels: tuple[str, ...]


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    body: str | None
    state: str
    head_branch: str
    base_branch: str
    head_sha: str
    merge_commit_sha: str | None = None
    base_repository_id: int | None = None
    head_repository_id: int | None = None
    base_repository: str | None = None
    head_repository: str | None = None
    base_sha: str | None = None


@dataclass(frozen=True)
class PullRequestFile:
    filename: str
    status: str
    additions: int
    deletions: int
    changes: int
    patch: str | None
    previous_filename: str | None


@dataclass(frozen=True)
class PullRequestReview:
    id: int
    state: str
    commit_sha: str | None
    body: str | None = None
    reviewer_id: int | None = None
    reviewer_type: str | None = None


class GitHubError(RuntimeError):
    """A GitHub request failed with a safe, locally generated message."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GitHubAuthenticationError(GitHubError):
    pass


class GitHubPermissionError(GitHubError):
    pass


class GitHubRateLimitError(GitHubError):
    pass


class GitHubNetworkError(GitHubError):
    pass


class GitHubResponseError(GitHubError):
    pass


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _positive_number(number: int) -> None:
    if type(number) is not int or not 0 < number <= 2**63 - 1:
        raise ValueError("Expected a positive GitHub number")


def _field(record, key, expected_type, *, optional=False):
    if isinstance(record, dict):
        value = record.get(key)
        if type(value) is expected_type or (optional and value is None):
            return value
    raise GitHubResponseError("Unexpected GitHub response structure")


def _repository_id(side: dict) -> int | None:
    repo = _field(side, "repo", dict, optional=True)
    return _field(repo, "id", int) if repo is not None else None


def _repository_name(side: dict) -> str | None:
    repo = _field(side, "repo", dict, optional=True)
    return _field(repo, "full_name", str, optional=True) if repo is not None else None


def _pull_request(data) -> PullRequest:
    head = _field(data, "head", dict)
    base = _field(data, "base", dict)
    return PullRequest(
        _field(data, "number", int),
        _field(data, "title", str),
        _field(data, "body", str, optional=True),
        _field(data, "state", str),
        _field(head, "ref", str),
        _field(base, "ref", str),
        _field(head, "sha", str),
        _field(data, "merge_commit_sha", str, optional=True),
        _repository_id(base),
        _repository_id(head),
        _repository_name(base),
        _repository_name(head),
        _field(base, "sha", str, optional=True),
    )


def _secondary_rate_limit(error: HTTPError) -> bool:
    try:
        data = json.loads(error.read(16_384))
    except (OSError, HTTPException, ValueError, RecursionError):
        return False
    message = data.get("message") if isinstance(data, dict) else None
    return isinstance(message, str) and "secondary rate limit" in message.lower()


def _http_failure(error: HTTPError) -> GitHubError:
    status = error.code
    headers = error.headers or {}
    if status == 401:
        return GitHubAuthenticationError("GitHub authentication failed", status)
    if status == 429 or (
        status == 403 and (
            headers.get("X-RateLimit-Remaining") == "0"
            or "Retry-After" in headers
            or _secondary_rate_limit(error)
        )
    ):
        return GitHubRateLimitError("GitHub REST API rate limit exceeded", status)
    if status == 403:
        return GitHubPermissionError("GitHub denied the request", status)
    return GitHubError(f"GitHub returned HTTP {status}", status)


def _configured_repository() -> str:
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not _REPOSITORY.fullmatch(repository) or repository.split("/")[1] in {".", ".."}:
        raise ValueError("GITHUB_REPOSITORY must be a valid owner/repository")
    return repository


class GitHubClient:
    """Return untrusted GitHub content as data. Writes require a configured token."""

    def __init__(self, *, timeout: float = 15.0, token_provider: Callable[[], str] | None = None) -> None:
        self.repository = _configured_repository()
        if type(timeout) not in (int, float) or not 0 < timeout or not math.isfinite(timeout):
            raise ValueError("GitHub timeout must be positive and finite")
        token = os.environ.get("GITHUB_TOKEN", "").strip() if token_provider is None else ""
        if token and not re.fullmatch(r"[!-~]+", token):
            raise GitHubAuthenticationError("Invalid GITHUB_TOKEN format")
        self._base_url = f"{_API}/repos/{self.repository}"
        self._token = token
        self._token_provider = token_provider
        self._timeout = timeout
        self._opener = build_opener(_NoRedirects())

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "software-factory",
        }
        token = self._token
        if self._token_provider is not None:
            token = self._token_provider()
            if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
                raise GitHubAuthenticationError("The GitHub token provider returned an invalid token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _request(self, path: str, payload: dict | None = None, *, max_bytes: int | None = None) -> tuple[object, bool]:
        headers = self._headers()
        if payload is not None:
            if "Authorization" not in headers:
                raise GitHubAuthenticationError("GITHUB_TOKEN is required for GitHub writes")
            headers["Content-Type"] = "application/json"
        request = Request(
            self._base_url + path,
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            headers=headers,
        )

        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read() if max_bytes is None else response.read(max_bytes + 1)
                if max_bytes is not None and len(raw) > max_bytes:
                    raise GitHubResponseError("GitHub response exceeds the size limit")
                data = json.loads(raw)
                next_page = bool(_NEXT_LINK.search(response.headers.get("Link", "")))
                return data, next_page
        except HTTPError as error:
            with error:
                failure = _http_failure(error)
        except TimeoutError:
            failure = GitHubNetworkError("GitHub request timed out")
        except URLError as error:
            message = (
                "GitHub request timed out"
                if isinstance(error.reason, TimeoutError)
                else "GitHub network request failed"
            )
            failure = GitHubNetworkError(message)
        except (OSError, HTTPException):
            failure = GitHubNetworkError("GitHub network request failed")
        except (ValueError, RecursionError):
            failure = GitHubResponseError("GitHub returned invalid JSON")
        raise failure

    def get_repository_id(self) -> int:
        data, _ = self._request("", max_bytes=_MAX_ACTIONS_JSON)
        identity = _field(data, "id", int)
        if identity <= 0 or _field(data, "full_name", str).casefold() != self.repository.casefold():
            raise GitHubResponseError("Unexpected repository identity")
        return identity

    def get_branch_sha(self, branch: str) -> str:
        if not re.fullmatch(r"main|coding/issue-[1-9][0-9]*-[0-9a-f]{32}", branch):
            raise ValueError("Invalid factory branch")
        data, _ = self._request(f"/git/ref/heads/{branch}", max_bytes=_MAX_ACTIONS_JSON)
        obj = _field(data, "object", dict)
        sha = _field(obj, "sha", str)
        if (_field(data, "ref", str) != f"refs/heads/{branch}"
                or _field(obj, "type", str) != "commit" or not _SHA.fullmatch(sha)):
            raise GitHubResponseError("Unexpected branch identity")
        return sha

    def get_issue(self, issue_number: int) -> Issue:
        _positive_number(issue_number)
        data, _ = self._request(f"/issues/{issue_number}")
        if isinstance(data, dict) and "pull_request" in data:
            raise GitHubResponseError("Expected an issue, received a pull request")
        return Issue(
            _field(data, "number", int),
            _field(data, "title", str),
            _field(data, "body", str, optional=True),
            _field(data, "state", str),
            tuple(_field(label, "name", str) for label in _field(data, "labels", list)),
        )

    def get_pull_request(self, pr_number: int) -> PullRequest:
        _positive_number(pr_number)
        data, _ = self._request(f"/pulls/{pr_number}")
        return _pull_request(data)

    def get_pull_request_files(self, pr_number: int) -> list[PullRequestFile]:
        _positive_number(pr_number)
        files = []
        # GitHub exposes up to 3,000 files. Build page URLs locally so Link
        # headers cannot redirect credentials to another endpoint.
        for page in range(1, 31):
            data, next_page = self._request(f"/pulls/{pr_number}/files?per_page=100&page={page}")
            if not isinstance(data, list):
                raise GitHubResponseError("Unexpected GitHub response structure")
            files.extend(
                PullRequestFile(
                    _field(item, "filename", str),
                    _field(item, "status", str),
                    _field(item, "additions", int),
                    _field(item, "deletions", int),
                    _field(item, "changes", int),
                    _field(item, "patch", str, optional=True),
                    _field(item, "previous_filename", str, optional=True),
                )
                for item in data
            )
            if not next_page:
                return files
        return files

    def list_pull_request_reviews(self, pr_number: int) -> list[PullRequestReview]:
        """Read submitted reviews in GitHub's chronological order."""
        _positive_number(pr_number)
        reviews = []
        for page in range(1, 11):
            data, next_page = self._request(
                f"/pulls/{pr_number}/reviews?per_page=100&page={page}", max_bytes=_MAX_ACTIONS_JSON,
            )
            if not isinstance(data, list):
                raise GitHubResponseError("Unexpected GitHub review response structure")
            for item in data:
                user = _field(item, "user", dict, optional=True)
                reviews.append(PullRequestReview(
                    _field(item, "id", int), _field(item, "state", str),
                    _field(item, "commit_id", str, optional=True), _field(item, "body", str, optional=True),
                    _field(user, "id", int) if user is not None else None,
                    _field(user, "type", str) if user is not None else None,
                ))
            if not next_page:
                return reviews
        raise GitHubResponseError("GitHub review history exceeds the page limit")

    def get_workflow(self, filename: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.ya?ml", filename):
            raise ValueError("Invalid workflow filename")
        return self._actions_object(f"/actions/workflows/{filename}")

    def get_workflow_run(self, run_id: int) -> dict:
        _positive_number(run_id)
        return self._actions_object(f"/actions/runs/{run_id}")

    def list_workflow_runs(self, workflow_id: int, head_sha: str) -> list:
        _positive_number(workflow_id)
        if not isinstance(head_sha, str) or not _SHA.fullmatch(head_sha):
            raise ValueError("Expected a full GitHub commit SHA")
        return self._actions_list(
            f"/actions/workflows/{workflow_id}/runs", "workflow_runs",
            {"event": "pull_request", "head_sha": head_sha},
        )

    def list_workflow_jobs(self, run_id: int, attempt: int) -> list:
        _positive_number(run_id)
        _positive_number(attempt)
        return self._actions_list(f"/actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs", {})

    def list_run_artifacts(self, run_id: int, name: str) -> list:
        _positive_number(run_id)
        return self._actions_list(f"/actions/runs/{run_id}/artifacts", "artifacts", {"name": name})

    def _actions_object(self, path: str) -> dict:
        data, _ = self._request(path, max_bytes=_MAX_ACTIONS_JSON)
        if not isinstance(data, dict):
            raise GitHubResponseError("Invalid GitHub Actions metadata")
        return data

    def _actions_list(self, path: str, key: str, filters: dict) -> list:
        items = []
        for page in range(1, 11):
            query = urlencode({**filters, "per_page": 100, "page": page})
            data, next_page = self._request(f"{path}?{query}", max_bytes=_MAX_ACTIONS_JSON)
            items.extend(_field(data, key, list))
            total = _field(data, "total_count", int)
            if not next_page:
                if len(items) != total or total >= 1000:
                    raise GitHubResponseError("Incomplete GitHub Actions metadata")
                return items
        raise GitHubResponseError("GitHub Actions listing exceeds the page limit")

    def download_artifact(self, artifact_id: int) -> bytes:
        _positive_number(artifact_id)
        return self._download_actions_file(f"/actions/artifacts/{artifact_id}/zip", MAX_ARTIFACT_BYTES)

    def download_step_log(self, job_id: int, step_number: int) -> bytes:
        _positive_number(job_id)
        _positive_number(step_number)
        return self._download_actions_file(
            f"/actions/jobs/{job_id}/steps/{step_number}/logs", MAX_STEP_LOG_BYTES,
            api_version="2026-03-10",
        )

    def _download_actions_file(self, path: str, max_bytes: int, *, api_version: str = "2022-11-28") -> bytes:
        headers = self._headers()
        if "Authorization" not in headers:
            raise GitHubAuthenticationError("An Actions read token is required to download CI evidence")
        headers["X-GitHub-Api-Version"] = api_version
        request = Request(self._base_url + path, headers=headers)
        location = ""
        failure = None
        try:
            with self._opener.open(request, timeout=self._timeout):
                raise GitHubResponseError("GitHub did not redirect the artifact download")
        except HTTPError as error:
            with error:
                if error.code == 302:
                    location = (error.headers or {}).get("Location", "")
                else:
                    failure = _http_failure(error)
        except (URLError, OSError, HTTPException):
            failure = GitHubNetworkError("GitHub artifact request failed")
        if failure is not None:
            raise failure

        # Use a new request and reject even credential-free secondary redirects.
        try:
            url = urlsplit(location)
            host = url.hostname or ""
            if (
                len(location) > 8192 or any(ord(char) < 33 or ord(char) > 126 for char in location)
                or url.scheme != "https" or url.netloc != host
                or not (host.endswith((".blob.core.windows.net", ".actions.githubusercontent.com"))
                        or host in {"github-cloud.githubusercontent.com", "objects.githubusercontent.com"})
                or url.fragment or not url.path.startswith("/")
            ):
                raise ValueError("Unexpected artifact storage URL")
            request = Request(location, headers={"User-Agent": "software-factory"})
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise GitHubResponseError("GitHub Actions download exceeds the size limit")
                return raw
        except HTTPError as error:
            with error:
                failure = GitHubError("CI artifact is unavailable from GitHub storage", error.code)
        except (URLError, OSError, HTTPException):
            failure = GitHubNetworkError("CI artifact download failed")
        except ValueError:
            failure = GitHubResponseError("Invalid GitHub artifact storage redirect")
        raise failure

    def create_pull_request(self, title: str, body: str, head: str, base: str) -> PullRequest:
        data, _ = self._request("/pulls", {"title": title, "body": body, "head": head, "base": base})
        return _pull_request(data)

    def submit_review(self, pr_number: int, verdict: str, body: str, commit_sha: str) -> PullRequestReview:
        _positive_number(pr_number)
        if not isinstance(verdict, str) or verdict not in _VERDICTS:
            raise ValueError("Expected APPROVE, REQUEST_CHANGES or COMMENT")
        if not isinstance(commit_sha, str) or not _SHA.fullmatch(commit_sha):
            raise ValueError("Expected a full GitHub commit SHA")
        data, _ = self._request(
            f"/pulls/{pr_number}/reviews", {"event": verdict, "body": body, "commit_id": commit_sha}
        )
        user = _field(data, "user", dict, optional=True)
        return PullRequestReview(
            _field(data, "id", int), _field(data, "state", str), _field(data, "commit_id", str),
            _field(data, "body", str, optional=True),
            _field(user, "id", int) if user is not None else None,
            _field(user, "type", str) if user is not None else None,
        )
