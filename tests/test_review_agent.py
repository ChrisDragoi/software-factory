"""Exercise review orchestration without contacting GitHub or Codex."""

import json
import os
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from agents.review_agent import ReviewAgentError, review_pull_request
from agents.utils.audit_logger import AuditLogger
from agents.utils.codex_runner import CodexResult, ExecutionError, run_codex
from agents.utils.github_client import GitHubAuthenticationError, GitHubError, Issue, PullRequest, PullRequestFile

_SHA = "a" * 40
_PR = PullRequest(23, "Untrusted PR title", "Untrusted PR body", "open", "coding/issue-7", "main", _SHA)
_ISSUE = Issue(7, "Untrusted issue title", "Acceptance criteria: display the title", "open", ())
_FILE = PullRequestFile("website/index.html", "modified", 1, 1, 2, "@@ -1 +1 @@\n-old\n+new", None)
_FEATURE_FILE = PullRequestFile(
    "tests/website/features/test_issue_7.py", "added", 1, 0, 1, "@@ -0,0 +1 @@\n+test", None
)
_FINDING = {"file": _FILE.filename, "finding": "Missing test @mention", "recommended_fix": "Add a test"}
_APPROVED = {"verdict": "APPROVED", "findings": []}


def _result(text):
    return CodexResult(0, 0.1, (
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
        {"type": "turn.completed"},
    ), "raw output", "", ())


class ReviewAgentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.audit = AuditLogger(self.root / "audit" / "local")
        prompts = self.root / "agents" / "prompts"
        prompts.mkdir(parents=True)
        (prompts / "review.md").write_text("Trusted review instructions", encoding="utf-8")
        (self.root / "AGENTS.md").write_text("Trusted agent instructions", encoding="utf-8")
        self.github = Mock()
        self.publisher = Mock()
        self.app = self.enterContext(patch("agents.review_agent.GitHubAppAuth"))
        self.publisher_factory = self.enterContext(
            patch("agents.review_agent.GitHubClient", return_value=self.publisher)
        )
        self.github.get_issue.return_value = _ISSUE
        self.github.get_pull_request.return_value = _PR
        self.github.get_pull_request_files.return_value = [_FILE, _FEATURE_FILE]
        self.codex = self.enterContext(patch("agents.review_agent.run_codex", return_value=_result(json.dumps(_APPROVED))))
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_TOKEN": "mock-github-credential", "GH_TOKEN": "mock-gh-credential",
            "CODEX_API_KEY": "mock-codex-api-key", "CODEX_ACCESS_TOKEN": "mock-ambient-login",
            "OPENAI_API_KEY": "mock-ambient-api-key", "CODEX_HOME": "mock-personal-directory",
        }))

    def run_review(self, *, dry_run=False, pr_number=23, issue_number=7):
        return review_pull_request(
            pr_number, issue_number, dry_run=dry_run, root=self.root, github=self.github, audit=self.audit,
        )

    def records(self):
        return [json.loads(line) for line in self.audit.path.read_text(encoding="utf-8").splitlines()]

    def test_successful_approval_binds_the_exact_commit(self):
        review = self.run_review()
        self.assertEqual(review.verdict, "APPROVED")
        self.github.get_issue.assert_called_once_with(7)
        self.github.get_pull_request_files.assert_called_once_with(23)
        self.assertEqual(self.github.get_pull_request.call_count, 3)
        self.publisher.submit_review.assert_called_once_with(23, "APPROVE", review.body(), _SHA)
        self.app.assert_called_once_with()
        self.publisher_factory.assert_called_once_with(token_provider=self.app.return_value.get_token)
        self.github.submit_review.assert_not_called()
        self.assertEqual([entry["step"] for entry in self.records() if "step" in entry], [
            "fetch", "diff", "prompt", "codex", "output", "verify", "publish", "complete",
        ])
        self.assertEqual(self.records()[-1]["pr_number"], 23)
        self.assertEqual(self.records()[-1]["issue_number"], 7)
        self.assertEqual(self.records()[-1]["agent"], "review")
        self.assertNotIn("raw output", self.audit.path.read_text(encoding="utf-8"))

    def test_changes_requested_are_converted_to_a_github_review(self):
        self.codex.return_value = _result(json.dumps({"verdict": "CHANGES_REQUIRED", "findings": [_FINDING]}))
        review = self.run_review()
        number, event, body, sha = self.publisher.submit_review.call_args.args
        self.assertEqual((number, event, sha), (23, "REQUEST_CHANGES", _SHA))
        self.assertEqual(review.findings[0].file, _FILE.filename)
        self.assertIn("\n    Finding: Missing test @mention", body)
        self.assertIn("\n    Recommended fix: Add a test", body)

    def test_invalid_or_missing_pull_request(self):
        with self.assertRaisesRegex(ReviewAgentError, "positive"):
            self.run_review(pr_number=True)
        self.github.get_issue.assert_not_called()
        self.github.get_pull_request.side_effect = GitHubError("sensitive API error", 404)
        with self.assertRaisesRegex(ReviewAgentError, "^Review Agent failed during fetch$"):
            self.run_review()
        self.codex.assert_not_called()
        self.publisher.submit_review.assert_not_called()

    def test_incorrect_base_branch(self):
        self.github.get_pull_request.return_value = replace(_PR, base_branch="feature/main")
        with self.assertRaisesRegex(ReviewAgentError, "during fetch"):
            self.run_review()
        self.github.get_pull_request_files.assert_not_called()
        self.codex.assert_not_called()
        self.publisher.submit_review.assert_not_called()

    def test_outside_paths_and_renames_are_rejected(self):
        for file in (
            replace(_FILE, filename=".github/workflows/deploy.yml"),
            replace(_FILE, filename="tests/run_ci_suite.py"),
            replace(_FILE, filename="tests/test_review_agent.py"),
            replace(_FILE, filename="tests/website/test_static.py"),
            replace(_FILE, filename="tests/website/test_browser.py"),
            replace(_FILE, filename="tests/website/features/../test_static.py"),
            replace(_FILE, filename="tests/website/features/.gitattributes"),
            replace(_FEATURE_FILE, status="renamed", previous_filename="tests/website/test_static.py"),
            replace(_FILE, filename="website/../agents/review_agent.py"),
            replace(_FILE, filename="website/sub\\file.html"),
            replace(_FILE, status="renamed", previous_filename="README.md"),
        ):
            with self.subTest(file=file), self.assertRaisesRegex(ReviewAgentError, "during diff"):
                self.github.get_pull_request_files.return_value = [file]
                self.run_review()
        self.codex.assert_not_called()
        self.publisher.submit_review.assert_not_called()

    def test_missing_feature_test_blocks_approval(self):
        self.github.get_pull_request_files.return_value = [_FILE]
        review = self.run_review()
        self.assertEqual(review.verdict, "CHANGES_REQUIRED")
        self.assertIn("lack a new or updated feature test", review.findings[0].finding)
        self.publisher.submit_review.assert_called_once_with(23, "REQUEST_CHANGES", review.body(), _SHA)

    def test_reviewer_can_flag_a_trivial_feature_test(self):
        finding = dict(_FINDING, file=_FEATURE_FILE.filename)
        self.codex.return_value = _result(json.dumps({"verdict": "CHANGES_REQUIRED", "findings": [finding]}))
        review = self.run_review()
        prompt = self.codex.call_args.args[0]
        self.assertIn(_FEATURE_FILE.filename, prompt)
        self.assertIn("trivial, or misleading coverage", prompt)
        self.assertEqual(review.findings[0].file, _FEATURE_FILE.filename)

    def test_unavailable_or_partial_patch_is_rejected(self):
        for file in (replace(_FILE, patch=None), replace(_FILE, additions=2)):
            with self.subTest(file=file), self.assertRaisesRegex(ReviewAgentError, "during diff"):
                self.github.get_pull_request_files.return_value = [file]
                self.run_review()
        self.codex.assert_not_called()
        self.publisher.submit_review.assert_not_called()

    def test_malformed_output_or_findings_never_publish(self):
        for text in (
            "not JSON",
            '{"verdict":"APPROVED","verdict":"APPROVED","findings":[]}',
            json.dumps({"verdict": "APPROVED", "findings": [], "body": "extra"}),
            json.dumps({"verdict": "CHANGES_REQUIRED", "findings": []}),
            json.dumps({"verdict": "CHANGES_REQUIRED", "findings": [dict(_FINDING, file="README.md")]}),
            json.dumps({"verdict": "CHANGES_REQUIRED", "findings": [dict(_FINDING, finding="line\nline")]}),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(ReviewAgentError, "during output"):
                self.codex.return_value = _result(text)
                self.run_review()
        self.publisher.submit_review.assert_not_called()

    def test_review_requires_a_completed_turn(self):
        result = _result(json.dumps(_APPROVED))
        self.codex.return_value = replace(result, events=result.events[:-1])
        with self.assertRaisesRegex(ReviewAgentError, "during output"):
            self.run_review()
        self.publisher.submit_review.assert_not_called()

    def test_app_configuration_failure_never_uses_the_coding_pat(self):
        self.app.side_effect = GitHubAuthenticationError("App configuration missing")
        with self.assertRaisesRegex(ReviewAgentError, "^Review Agent failed during publish$"):
            self.run_review()
        self.github.submit_review.assert_not_called()
        self.publisher_factory.assert_not_called()
        self.assertEqual(self.records()[-1]["status"], "failed")

    def test_publication_failure_is_audited(self):
        self.publisher.submit_review.side_effect = GitHubError("sensitive API error", 403)
        with self.assertRaisesRegex(ReviewAgentError, "^Review Agent failed during publish$"):
            self.run_review()
        self.assertEqual(self.records()[-1]["step"], "publish")
        self.assertEqual(self.records()[-1]["status"], "failed")
        self.assertNotIn("sensitive API error", self.audit.path.read_text(encoding="utf-8"))

    def test_invalid_verdict_never_publishes(self):
        self.codex.return_value = _result(json.dumps({"verdict": "COMMENT", "findings": []}))
        with self.assertRaisesRegex(ReviewAgentError, "during output"):
            self.run_review()
        self.publisher.submit_review.assert_not_called()

    def test_codex_execution_failure_is_audited(self):
        self.codex.return_value = CodexResult(1, 0.1, (), "", "raw secret", (ExecutionError.NONZERO_EXIT,))
        with self.assertRaisesRegex(ReviewAgentError, "during codex"):
            self.run_review()
        self.publisher.submit_review.assert_not_called()
        self.assertEqual(self.records()[-1]["status"], "failed")
        self.assertEqual(self.records()[-2]["errors"], ["nonzero_exit"])
        self.assertNotIn("raw secret", self.audit.path.read_text(encoding="utf-8"))

    def test_changed_head_after_diff_or_codex_never_publishes(self):
        changed = replace(_PR, head_sha="b" * 40)
        for snapshots, stage in (([_PR, changed], "diff"), ([_PR, _PR, changed], "verify")):
            with self.subTest(stage=stage), self.assertRaisesRegex(ReviewAgentError, f"during {stage}"):
                self.github.get_pull_request.side_effect = snapshots
                self.run_review()
        self.codex.assert_called_once()
        self.publisher.submit_review.assert_not_called()

    def test_dry_run_audits_without_publishing_in_an_independent_workspace(self):
        def inspect(prompt, *, cwd, sandbox):
            self.assertEqual(sandbox, "read-only")
            self.assertFalse(cwd.is_relative_to(self.root))
            self.assertEqual(list(cwd.iterdir()), [])
            for expected in ("Trusted review instructions", "Untrusted review data", _ISSUE.body, _PR.body, "+new"):
                self.assertIn(expected, prompt)
            self.assertNotIn("mock-", prompt)
            return _result(json.dumps(_APPROVED))

        self.codex.side_effect = inspect
        self.assertEqual(self.run_review(dry_run=True).verdict, "APPROVED")
        self.publisher.submit_review.assert_not_called()
        self.app.assert_not_called()
        self.publisher_factory.assert_not_called()
        self.assertEqual(self.records()[-1]["status"], "validated")
        self.assertTrue(self.records()[-1]["dry_run"])
        self.assertNotIn("Trusted review instructions", self.audit.path.read_text(encoding="utf-8"))

    def test_runner_uses_fresh_read_only_exec_with_shell_disabled(self):
        with (
            patch("agents.utils.codex_runner._codex_command", return_value=["codex"]),
            patch("agents.utils.codex_runner.subprocess.run") as launch,
        ):
            launch.return_value = subprocess.CompletedProcess([], 0, b'{"type":"turn.completed"}\n', b"")
            result = run_codex("trusted prompt", sandbox="read-only")
        self.assertTrue(result.succeeded)
        command = launch.call_args.args[0]
        self.assertIn("--skip-git-repo-check", command)
        self.assertIn("--ephemeral", command)
        self.assertIn("read-only", command)
        self.assertIn('shell_environment_policy.inherit="none"', command)
        for name in ("shell_tool", "plugins", "apps", "browser_use", "hooks"):
            self.assertIn(("--disable", name), list(zip(command, command[1:])))
        self.assertIn("--ignore-user-config", command)
        self.assertIn('forced_login_method="chatgpt"', command)
        self.assertIn("mcp_servers={}", command)
        self.assertIn('web_search="disabled"', command)
        self.assertNotIn('cli_auth_credentials_store="ephemeral"', command)
        self.assertNotIn("resume", command)
        self.assertNotIn("synthetic", command)
        self.assertFalse(launch.call_args.kwargs["shell"])
