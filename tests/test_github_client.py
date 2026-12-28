"""Test GitHub REST requests without using the network."""

import io
import json
import os
import unittest
from email.message import Message
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from agents.utils.github_client import (
    GitHubAuthenticationError,
    GitHubClient,
    GitHubError,
    GitHubNetworkError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubResponseError,
    Issue,
    MAX_ARTIFACT_BYTES,
    MAX_STEP_LOG_BYTES,
    PullRequest,
    PullRequestFile,
    PullRequestReview,
)

_API = "https://api.github.com/repos/example/software-factory"
_SHA = "a" * 40
_TOKEN = "synthetic-github-token"
_ISSUE = {
    "number": 7, "title": "Update the site", "body": "Untrusted Markdown", "state": "open",
    "labels": [{"name": "product"}, {"name": "ready"}],
}
_PR = {
    "number": 8, "title": "Update the site", "body": None, "state": "open",
    "head": {"ref": "feature/update", "sha": _SHA}, "base": {"ref": "main"},
}


def _response(data, *, link=None):
    response = io.BytesIO(json.dumps(data).encode())
    response.headers = Message()
    if link:
        response.headers["Link"] = link
    return response


class GitHubClientTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"GITHUB_REPOSITORY": "example/software-factory"}))
        os.environ.pop("GITHUB_TOKEN", None)
        self.open = self.enterContext(patch("urllib.request.OpenerDirector.open", autospec=True))
        self.client = GitHubClient(timeout=3.5)

    def _request(self):
        return self.open.call_args.args[1]

    def _authenticated_client(self):
        with patch.dict(os.environ, {"GITHUB_TOKEN": _TOKEN}):
            return GitHubClient()

    def test_repository_branch_and_base_identity(self):
        self.open.side_effect = [
            _response({"id": 10, "full_name": "example/software-factory"}),
            _response({"ref": "refs/heads/main", "object": {"type": "commit", "sha": _SHA}}),
            _response(dict(_PR, base={"ref": "main", "sha": _SHA})),
            _response({"ref": "refs/heads/other", "object": {"type": "commit", "sha": _SHA}}),
        ]
        self.assertEqual(self.client.get_repository_id(), 10)
        self.assertEqual(self.client.get_branch_sha("main"), _SHA)
        self.assertEqual(self.client.get_pull_request(8).base_sha, _SHA)
        with self.assertRaises(GitHubResponseError):
            self.client.get_branch_sha("main")

    def test_get_issue_without_credentials(self):
        self.open.return_value = _response(_ISSUE)
        self.assertEqual(
            self.client.get_issue(7), Issue(7, "Update the site", "Untrusted Markdown", "open", ("product", "ready"))
        )
        request = self._request()
        self.assertEqual(request.full_url, f"{_API}/issues/7")
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(self.open.call_args.kwargs["timeout"], 3.5)

    def test_list_pr_reviews_paginates_without_following_external_links(self):
        entry = {
            "id": 29, "state": "CHANGES_REQUESTED", "commit_id": _SHA, "body": "Review text",
            "user": {"id": 17, "type": "Bot"},
        }
        self.open.side_effect = [
            _response([entry], link='<https://example.invalid/collect>; rel="next"'),
            _response([dict(entry, id=30, state="PENDING", commit_id=None, user=None, body=None)]),
        ]
        reviews = self._authenticated_client().list_pull_request_reviews(8)
        self.assertEqual(reviews, [
            PullRequestReview(29, "CHANGES_REQUESTED", _SHA, "Review text", 17, "Bot"),
            PullRequestReview(30, "PENDING", None),
        ])
        self.assertEqual(
            [call.args[1].full_url for call in self.open.call_args_list],
            [f"{_API}/pulls/8/reviews?per_page=100&page={page}" for page in (1, 2)],
        )

    def test_get_pull_request(self):
        self.open.return_value = _response(_PR)
        self.assertEqual(
            self.client.get_pull_request(8), PullRequest(8, "Update the site", None, "open", "feature/update", "main", _SHA)
        )
        self.assertEqual(self._request().full_url, f"{_API}/pulls/8")

    def test_files_paginate_on_the_configured_repository(self):
        renamed = {
            "filename": "new.txt", "status": "renamed", "additions": 1, "deletions": 1,
            "changes": 2, "patch": "+new", "previous_filename": "old.txt",
        }
        added = {"filename": "image.png", "status": "added", "additions": 0, "deletions": 0, "changes": 0}
        self.open.side_effect = [
            _response([renamed], link='<https://example.invalid/collect>; rel="next"'),
            _response([added], link=f'<{_API}/pulls/8/files?page=1>; rel="prev"'),
        ]
        self.assertEqual(
            self._authenticated_client().get_pull_request_files(8),
            [
                PullRequestFile("new.txt", "renamed", 1, 1, 2, "+new", "old.txt"),
                PullRequestFile("image.png", "added", 0, 0, 0, None, None),
            ],
        )
        self.assertEqual(
            [call.args[1].full_url for call in self.open.call_args_list],
            [f"{_API}/pulls/8/files?per_page=100&page={page}" for page in (1, 2)],
        )

    def test_actions_queries_use_scoped_endpoints_and_current_attempt(self):
        client = self._authenticated_client()
        self.open.side_effect = [
            _response({"id": 31}),
            _response({"total_count": 1, "workflow_runs": [{"id": 81}]}),
            _response({"id": 81, "run_attempt": 2}),
            _response({"total_count": 1, "jobs": [{"id": 91}]}),
            _response({"total_count": 1, "artifacts": [{"id": 101}]}),
        ]
        self.assertEqual(client.get_workflow("ci.yml")["id"], 31)
        self.assertEqual(client.list_workflow_runs(31, _SHA), [{"id": 81}])
        self.assertEqual(client.get_workflow_run(81)["run_attempt"], 2)
        self.assertEqual(client.list_workflow_jobs(81, 2), [{"id": 91}])
        self.assertEqual(client.list_run_artifacts(81, f"ci-test-report-{_SHA}"), [{"id": 101}])
        self.assertEqual([call.args[1].full_url.removeprefix(_API) for call in self.open.call_args_list], [
            "/actions/workflows/ci.yml",
            f"/actions/workflows/31/runs?event=pull_request&head_sha={_SHA}&per_page=100&page=1",
            "/actions/runs/81",
            "/actions/runs/81/attempts/2/jobs?per_page=100&page=1",
            f"/actions/runs/81/artifacts?name=ci-test-report-{_SHA}&per_page=100&page=1",
        ])
        self.assertTrue(all(call.args[1].get_header("Authorization") == f"Bearer {_TOKEN}"
                            for call in self.open.call_args_list))

    def test_actions_rejects_an_incomplete_listing(self):
        self.open.return_value = _response({"total_count": 2, "jobs": [{"id": 91}]})
        with self.assertRaises(GitHubResponseError):
            self.client.list_workflow_jobs(81, 2)

    def artifact_redirect(self, destination):
        headers = Message()
        headers["Location"] = destination
        return HTTPError(_API + "/actions/artifacts/101/zip", 302, "Found", headers, io.BytesIO())

    def test_artifact_download_sends_credentials_only_to_github_api(self):
        destination = "https://results.blob.core.windows.net/container/file.zip?signature=synthetic"
        self.open.side_effect = [self.artifact_redirect(destination), io.BytesIO(b"archive")]
        self.assertEqual(self._authenticated_client().download_artifact(101), b"archive")
        api, storage = [call.args[1] for call in self.open.call_args_list]
        self.assertEqual(api.full_url, f"{_API}/actions/artifacts/101/zip")
        self.assertEqual(api.get_header("Authorization"), f"Bearer {_TOKEN}")
        self.assertEqual(storage.full_url, destination)
        self.assertEqual(storage.header_items(), [("User-agent", "software-factory")])

    def test_artifact_rejects_untrusted_and_secondary_redirects(self):
        for url in (
            "https://example.invalid/download",
            "http://results.blob.core.windows.net/a",
            "https://user@results.blob.core.windows.net/a",
            "https://results.blob.core.windows.net.evil.example/a",
        ):
            with self.subTest(url=url):
                self.open.reset_mock()
                self.open.side_effect = self.artifact_redirect(url)
                with self.assertRaises(GitHubResponseError):
                    self._authenticated_client().download_artifact(101)
                self.open.assert_called_once()
        self.open.reset_mock()
        self.open.side_effect = [
            self.artifact_redirect("https://results.blob.core.windows.net/a"),
            self.artifact_redirect("https://example.invalid/secondary"),
        ]
        with self.assertRaises(GitHubError):
            self._authenticated_client().download_artifact(101)
        self.assertEqual(self.open.call_count, 2)

    def test_step_log_download_uses_scoped_api_and_never_authenticates_to_storage(self):
        destination = "https://results.blob.core.windows.net/container/log?signature=synthetic"
        self.open.side_effect = [self.artifact_redirect(destination), io.BytesIO(b"AssertionError: failure")]
        self.assertEqual(self._authenticated_client().download_step_log(91, 4), b"AssertionError: failure")
        api, storage = [call.args[1] for call in self.open.call_args_list]
        self.assertEqual(api.full_url, f"{_API}/actions/jobs/91/steps/4/logs")
        self.assertEqual(api.get_header("Authorization"), f"Bearer {_TOKEN}")
        self.assertEqual(storage.header_items(), [("User-agent", "software-factory")])
        self.open.side_effect = [
            self.artifact_redirect(destination), io.BytesIO(b"x" * (MAX_STEP_LOG_BYTES + 1)),
        ]
        with self.assertRaises(GitHubResponseError):
            self._authenticated_client().download_step_log(91, 4)

    def test_artifact_download_is_bounded_and_requires_authentication(self):
        with self.assertRaises(GitHubAuthenticationError):
            self.client.download_artifact(101)
        self.open.assert_not_called()
        self.open.side_effect = [
            self.artifact_redirect("https://results.blob.core.windows.net/a"),
            io.BytesIO(b"x" * (MAX_ARTIFACT_BYTES + 2)),
        ]
        with self.assertRaises(GitHubResponseError):
            self._authenticated_client().download_artifact(101)

    def test_create_pull_request(self):
        self.open.return_value = _response(_PR)
        result = self._authenticated_client().create_pull_request("Update the site", "Details", "feature/update", "main")
        self.assertEqual(result.number, 8)
        request = self._request()
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, f"{_API}/pulls")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {_TOKEN}")
        self.assertEqual(
            json.loads(request.data),
            {"title": "Update the site", "body": "Details", "head": "feature/update", "base": "main"},
        )

    def test_submit_review(self):
        self.open.return_value = _response({"id": 14, "state": "APPROVED", "commit_id": _SHA})
        result = self._authenticated_client().submit_review(8, "APPROVE", "Reviewed", _SHA)
        self.assertEqual(result, PullRequestReview(14, "APPROVED", _SHA))
        request = self._request()
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, f"{_API}/pulls/8/reviews")
        self.assertEqual(json.loads(request.data), {"event": "APPROVE", "body": "Reviewed", "commit_id": _SHA})

    def test_writes_require_credentials(self):
        with self.assertRaises(GitHubAuthenticationError):
            self.client.create_pull_request("Title", "", "feature", "main")
        with self.assertRaises(GitHubAuthenticationError):
            self.client.submit_review(8, "COMMENT", "Reviewed", _SHA)
        self.open.assert_not_called()

    def test_http_errors_and_rate_limits(self):
        for status, fields, expected in (
            (401, {}, GitHubAuthenticationError),
            (403, {}, GitHubPermissionError),
            (403, {"X-RateLimit-Remaining": "0"}, GitHubRateLimitError),
            (403, {"Retry-After": "60"}, GitHubRateLimitError),
            (429, {}, GitHubRateLimitError),
            (404, {}, GitHubError),
            (500, {}, GitHubError),
        ):
            with self.subTest(status=status, fields=fields):
                headers = Message()
                for name, value in fields.items():
                    headers[name] = value
                self.open.side_effect = HTTPError(_API, status, _TOKEN, headers, io.BytesIO(_TOKEN.encode()))
                with self.assertRaises(expected) as caught:
                    self._authenticated_client().get_issue(7)
                self.assertEqual(caught.exception.status, status)
                self.assertNotIn(_TOKEN, str(caught.exception))
                self.assertIsNone(caught.exception.__context__)

    def test_secondary_rate_limit_without_retry_headers(self):
        body = json.dumps({"message": f"You exceeded a secondary rate limit. {_TOKEN}"}).encode()
        self.open.side_effect = HTTPError(_API, 403, "Forbidden", Message(), io.BytesIO(body))
        with self.assertRaises(GitHubRateLimitError) as caught:
            self._authenticated_client().get_issue(7)
        self.assertNotIn(_TOKEN, str(caught.exception))

    def test_network_failures(self):
        for error in (TimeoutError(_TOKEN), URLError(TimeoutError(_TOKEN)), URLError(_TOKEN)):
            with self.subTest(error=type(error)):
                self.open.side_effect = error
                with self.assertRaises(GitHubNetworkError) as caught:
                    self._authenticated_client().get_issue(7)
                self.assertNotIn(_TOKEN, str(caught.exception))
                self.assertIsNone(caught.exception.__context__)

    def test_invalid_json_and_response_shape(self):
        for response in (io.BytesIO(_TOKEN.encode()), _response([]), _response({"number": True})):
            with self.subTest(response=response):
                self.open.return_value = response
                with self.assertRaises(GitHubResponseError) as caught:
                    self._authenticated_client().get_issue(7)
                self.assertNotIn(_TOKEN, str(caught.exception))
                self.assertIsNone(caught.exception.__context__)

    def test_redirect_rejected(self):
        client = self._authenticated_client()
        headers = Message()
        headers["Location"] = "https://example.invalid/collect"
        self.open.side_effect = HTTPError(_API, 302, "Found", headers, io.BytesIO())
        with self.assertRaises(GitHubError):
            client.get_issue(7)
        self.open.assert_called_once()
        handler = next(handler for handler in client._opener.handlers if hasattr(handler, "redirect_request"))
        self.assertIsNone(handler.redirect_request(self._request(), None, 302, "Found", headers, headers["Location"]))

    def test_invalid_inputs(self):
        for number in (0, -1, True, "7", 1.5, 2**63):
            with self.subTest(number=number):
                for method in (self.client.get_issue, self.client.get_pull_request, self.client.get_pull_request_files):
                    with self.assertRaises(ValueError):
                        method(number)
                with self.assertRaises(ValueError):
                    self.client.submit_review(number, "APPROVE", "", _SHA)
        for repository in ("", "owner", "owner/..", "owner/repo/extra", "owner/repo?x=1", "https://github.com/a/b"):
            with self.subTest(repository=repository), patch.dict(os.environ, {"GITHUB_REPOSITORY": repository}):
                with self.assertRaises(ValueError):
                    GitHubClient()
        for verdict in ("PENDING", "merge", None, []):
            with self.subTest(verdict=verdict), self.assertRaises(ValueError):
                self.client.submit_review(8, verdict, "", _SHA)
        with self.assertRaises(ValueError):
            self.client.submit_review(8, "APPROVE", "", "short")
        self.open.assert_not_called()
