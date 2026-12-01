"""GitHub REST access for the trusted Python orchestrator."""

import json
import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

_API = "https://api.github.com"
_REPOSITORY = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]{1,100}")
_SHA = re.compile(r"[0-9a-fA-F]{40}")
_VERDICTS = {"APPROVE", "REQUEST_CHANGES", "COMMENT"}
_NEXT_LINK = re.compile(r'<[^>]*>\s*;\s*rel="next"')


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
    commit_sha: str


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
        repository = _configured_repository()
        if type(timeout) not in (int, float) or not 0 < timeout or not math.isfinite(timeout):
            raise ValueError("GitHub timeout must be positive and finite")
        token = os.environ.get("GITHUB_TOKEN", "").strip() if token_provider is None else ""
        if token and not re.fullmatch(r"[!-~]+", token):
            raise GitHubAuthenticationError("Invalid GITHUB_TOKEN format")
        self._base_url = f"{_API}/repos/{repository}"
        self._token = token
        self._token_provider = token_provider
        self._timeout = timeout
        self._opener = build_opener(_NoRedirects())

    def _request(self, path: str, payload: dict | None = None) -> tuple[object, bool]:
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
        if payload is not None:
            if not token:
                raise GitHubAuthenticationError("GITHUB_TOKEN is required for GitHub writes")
            headers["Content-Type"] = "application/json"
        request = Request(
            self._base_url + path,
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            headers=headers,
        )

        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                data = json.loads(response.read())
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

    def get_issue(self, issue_number: int) -> Issue:
        _positive_number(issue_number)
        data, _ = self._request(f"/issues/{issue_number}")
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
        return PullRequestReview(_field(data, "id", int), _field(data, "state", str), _field(data, "commit_id", str))
