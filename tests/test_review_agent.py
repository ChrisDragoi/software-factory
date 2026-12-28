"""Exercise review orchestration without contacting GitHub or Codex."""

import hashlib
import io
import json
import os
import subprocess
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from agents.review_agent import ReviewAgentError, ReviewOutcome, review_pull_request, run_review
from agents.utils.contracts import Candidate, Effect, FailureCode, IssueIdentity, ReviewRequest
from agents.utils.audit_logger import AuditLogger
from agents.utils.review_provenance import ChangeStage, ProvenanceError, ReviewProvenance
from agents.utils.codex_runner import CodexResult, ExecutionError, run_codex
from agents.utils.github_client import GitHubAuthenticationError, GitHubError, Issue, PullRequest, PullRequestFile, PullRequestReview

_SHA = "a" * 40
_MERGE_SHA = "b" * 40
_PR = PullRequest(23, "Untrusted PR title", "Closes #7\nUntrusted PR body", "open",
                  "coding/issue-7-" + "0" * 32, "main", _SHA, _MERGE_SHA, 10, 10,
                  "example/software-factory", "example/software-factory", "c" * 40)
_CI_PATH = ".github/workflows/ci.yml"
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
        self.github.repository = "example/software-factory"
        self.github.get_workflow.return_value = {"id": 31, "path": _CI_PATH, "state": "active"}
        self.publisher.repository = self.github.repository
        self.app.return_value.resolve_bot_id.return_value = 17

        def submit(number, event, body, sha):
            state = "APPROVED" if event == "APPROVE" else "CHANGES_REQUESTED"
            receipt = PullRequestReview(42, state, sha, body, 17, "Bot")
            self.github.list_pull_request_reviews.return_value = [receipt]
            return receipt

        self.publisher.submit_review.side_effect = submit
        self.ci_run = {
            "id": 81, "run_number": 19, "run_attempt": 2, "workflow_id": 31, "event": "pull_request",
            "path": _CI_PATH, "head_sha": _SHA, "status": "completed", "conclusion": "success",
            "repository": {"id": 10, "full_name": self.github.repository},
            "head_repository": {"id": 10},
            "pull_requests": [{
                "number": 23, "head": {"sha": _SHA, "ref": _PR.head_branch, "repo": {"id": 10}},
                "base": {"ref": "main", "repo": {"id": 10}},
            }],
            "raw_metadata": "untrusted-ci-metadata",
        }
        self.github.list_workflow_runs.return_value = [self.ci_run]
        self.github.get_workflow_run.return_value = self.ci_run
        self.job = {
            "id": 91, "name": "CI Gate", "run_id": 81, "head_sha": _SHA,
            "status": "completed", "conclusion": "success",
        }
        self.github.list_workflow_jobs.return_value = [self.job]
        self.report = {
            "schema_version": 1, "event": "pull_request", "run_id": 81, "run_attempt": 2,
            "pr_head_sha": _SHA, "tested_sha": _MERGE_SHA,
            "suites": {"infrastructure": "success", "static": "success", "browser": "success"},
            "feature_tests": {"outcome": "success", "result": "success"},
            "secret_scan": {"outcome": "success", "worktree": "clean", "history": "clean"},
        }
        self.set_report(self.report)
        self.provenance = self.enterContext(patch(
            "agents.review_agent.collect_provenance",
            return_value=ReviewProvenance(
                _SHA, _MERGE_SHA, "c" * 40, "c" * 40,
                f"diff --git a/{_FILE.filename} b/{_FILE.filename}\n{_FILE.patch}\n"
                f"diff --git a/{_FEATURE_FILE.filename} b/{_FEATURE_FILE.filename}",
                (ChangeStage("initial_implementation", _SHA, ("c" * 40,)),),
            ),
        ))
        self.codex = self.enterContext(patch("agents.review_agent.run_codex", return_value=_result(json.dumps(_APPROVED))))
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_REVIEW_BOT_ID": "", "GITHUB_TOKEN": "mock-github-credential", "GH_TOKEN": "mock-gh-credential",
            "CODEX_API_KEY": "mock-codex-api-key", "CODEX_ACCESS_TOKEN": "mock-ambient-login",
            "OPENAI_API_KEY": "mock-ambient-api-key", "CODEX_HOME": "mock-personal-directory",
        }))

    def set_report(self, report, *, filename="ci-test-report.json"):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(filename, json.dumps(report) if isinstance(report, dict) else report)
        self.set_archive(stream.getvalue())

    def set_archive(self, raw):
        self.artifact = {
            "id": 101, "name": f"ci-test-report-{_SHA}", "expired": False, "size_in_bytes": len(raw),
            "expires_at": "2099-01-01T00:00:00Z",
            "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
            "workflow_run": {"id": 81, "repository_id": 10, "head_repository_id": 10, "head_sha": _SHA},
            "archive_download_url": "https://example.invalid/untrusted-ci-url",
        }
        self.github.list_run_artifacts.return_value = [self.artifact]
        self.github.download_artifact.return_value = raw

    def assert_ci_blocked(self, message):
        with self.assertRaisesRegex(ReviewAgentError, message):
            self.run_review()
        self.codex.assert_not_called()
        self.app.assert_not_called()
        self.publisher.submit_review.assert_not_called()

    def run_review(self, *, dry_run=False, pr_number=23, issue_number=7):
        return review_pull_request(
            pr_number, issue_number, dry_run=dry_run, root=self.root, github=self.github, audit=self.audit,
        )

    def records(self):
        return [json.loads(line) for line in self.audit.path.read_text(encoding="utf-8").splitlines()]

    def run_bound(self, *, dry_run=False):
        identity = IssueIdentity.from_issue(self.github.repository, 10, _ISSUE)
        request = ReviewRequest(Candidate.from_pr(identity, _PR), 17, dry_run=dry_run)
        return run_review(request, github=self.github, root=self.root, audit=self.audit)

    def test_manual_cli_forwards_provenance_and_dry_run(self):
        from agents.review_agent import main

        with patch("agents.review_agent.review_pull_request") as review, patch("builtins.print"):
            self.assertEqual(main(["23", "7", "--dry-run", "--provenance-audit", "trusted.jsonl"]), 0)
            review.assert_called_once_with(23, 7, dry_run=True, provenance_audit=Path("trusted.jsonl"))
            review.side_effect = ReviewAgentError("blocked")
            self.assertEqual(main(["23", "7"]), 1)

    def test_bound_review_receipt_and_dry_run(self):
        dry = self.run_bound(dry_run=True)
        self.assertEqual(dry.outcome, ReviewOutcome.VALIDATED_ONLY)
        self.assertEqual(dry.review.verdict, "APPROVED")
        self.assertIsNone(dry.receipt)
        self.assertEqual(dry.effect, Effect.NONE)
        self.publisher.submit_review.assert_not_called()
        result = self.run_bound()
        self.assertEqual(result.outcome, ReviewOutcome.APPROVED)
        self.assertEqual(result.effect, Effect.REMOTE_CONFIRMED)
        self.assertEqual(result.receipt, result.confirmed_review)
        self.assertEqual(result.evidence.tested_sha, _MERGE_SHA)
        self.assertEqual(result.receipt.reviewer_id, 17)
        event = next(e for e in self.records() if e.get("step") == "publish")
        self.assertEqual((event["review_id"], event["verdict"]), (42, "APPROVED"))

    def test_bound_rejects_stale_evidence_and_provenance_failure(self):
        dry = self.run_bound(dry_run=True)
        request = ReviewRequest(dry.candidate, 17, replace(dry.evidence, run_attempt=3))
        self.codex.reset_mock()
        result = run_review(request, github=self.github, root=self.root, audit=self.audit)
        self.assertEqual(result.failure.code, FailureCode.STALE)
        self.provenance.side_effect = ProvenanceError("Missing trusted revision")
        self.assertEqual(self.run_bound().failure.code, FailureCode.PROVENANCE)
        self.codex.assert_not_called()
        self.publisher.submit_review.assert_not_called()

    def test_bound_changes_requested(self):
        self.codex.return_value = _result(json.dumps({"verdict": "CHANGES_REQUIRED", "findings": [_FINDING]}))
        result = self.run_bound()
        self.assertEqual(result.outcome, ReviewOutcome.CHANGES_REQUESTED)
        self.assertEqual(result.confirmed_review.state, "CHANGES_REQUESTED")

    def test_wrong_issue_or_repository_blocks_review(self):
        for changed in ({"body": "Closes #8"}, {"head_branch": _PR.head_branch.replace("issue-7", "issue-8")},
                        {"head_repository_id": 11}, {"head_repository": "fork/site"}):
            with self.subTest(changed=changed):
                self.github.get_pull_request.return_value = replace(_PR, **changed)
                self.assertEqual(self.run_bound().outcome, ReviewOutcome.BLOCKED)
        self.codex.assert_not_called()
        self.publisher.submit_review.assert_not_called()

    def test_unconfirmed_review_never_returns_approval(self):
        submit = self.publisher.submit_review.side_effect
        for change in ({"reviewer_id": 18}, {"reviewer_type": "User"}, {"commit_sha": "d" * 40},
                       {"state": "CHANGES_REQUESTED"}, {"id": 43}, {"body": "different"}):
            with self.subTest(change=change):
                def disagree(*args):
                    receipt = submit(*args)
                    self.github.list_pull_request_reviews.return_value = [replace(receipt, **change)]
                    return receipt

                self.publisher.submit_review.side_effect = disagree
                result = self.run_bound()
                self.assertEqual(result.failure.code, FailureCode.REMOTE_UNKNOWN)
                self.assertEqual(result.outcome, ReviewOutcome.BLOCKED)
                self.assertEqual(result.receipt.id, 42)
                self.assertIsNone(result.confirmed_review)

    def test_uncertain_publication_and_retryable_read(self):
        self.publisher.submit_review.side_effect = TimeoutError("private")
        result = self.run_bound()
        self.assertEqual(result.effect, Effect.REMOTE_UNKNOWN)
        self.assertEqual(result.failure.code, FailureCode.REMOTE_UNKNOWN)
        self.github.get_issue.side_effect = GitHubError("private", 503)
        result = self.run_bound()
        self.assertEqual(result.failure.code, FailureCode.TRANSIENT_READ)
        self.assertEqual(result.effect, Effect.NONE)

    def test_successful_approval_binds_the_exact_commit(self):
        review = self.run_review()
        self.assertEqual(review.verdict, "APPROVED")
        self.assertEqual(self.github.get_issue.call_count, 3)
        self.github.get_pull_request_files.assert_called_once_with(23)
        self.assertEqual(self.github.get_pull_request.call_count, 5)
        self.assertEqual(self.github.list_workflow_jobs.call_count, 2)
        self.github.list_workflow_jobs.assert_called_with(81, 2)
        self.assertEqual(self.github.download_artifact.call_count, 2)
        self.github.download_artifact.assert_called_with(101)
        self.publisher.list_run_artifacts.assert_not_called()
        self.github.submit_review.assert_not_called()
        for stage in ("ci", "ci_recheck"):
            event = next(record for record in self.records() if record.get("step") == stage)
            self.assertEqual(
                tuple(event[key] for key in ("run_id", "run_attempt", "pr_head_sha", "tested_sha")),
                (81, 2, _SHA, _MERGE_SHA),
            )
        prompt = self.codex.call_args.args[0]
        self.assertIn("Verified CI summary", prompt)
        self.assertIn(_MERGE_SHA, prompt)
        self.assertNotIn("untrusted-ci", prompt)
        self.publisher.submit_review.assert_called_once_with(23, "APPROVE", review.body(), _SHA)
        self.app.assert_called_once_with()
        self.publisher_factory.assert_called_once_with(token_provider=self.app.return_value.get_token)
        self.github.submit_review.assert_not_called()
        self.assertEqual([entry["step"] for entry in self.records() if "step" in entry], [
            "fetch", "diff", "ci", "provenance", "prompt", "codex", "output", "verify", "ci_recheck", "publish", "complete",
        ])
        self.assertEqual(self.records()[-1]["pr_number"], 23)
        self.assertEqual(self.records()[-1]["issue_number"], 7)
        self.assertEqual(self.records()[-1]["agent"], "review")
        self.assertNotIn("raw output", self.audit.path.read_text(encoding="utf-8"))

    def test_review_context_binds_recovery_patch_to_actual_stage_and_head(self):
        verified = self.provenance.return_value
        self.provenance.return_value = replace(verified, history=(
            ChangeStage("initial_implementation", "d" * 40, ("c" * 40,)),
            ChangeStage("ci_recovery", _SHA, ("d" * 40,), "recovery test patch", (_FEATURE_FILE.filename,)),
        ))
        self.run_review(dry_run=True)
        prompt = self.codex.call_args.args[0]
        data = json.loads(prompt.split("Untrusted review data:\n", 1)[1])["git_evidence"]
        self.assertEqual(data["head_sha"], _SHA)
        self.assertIn(_FILE.filename, data["full_patch"])
        self.assertEqual(data["history"][1]["changed_paths"], [_FEATURE_FILE.filename])
        self.assertEqual(data["history"][1]["recovery_patch"], "recovery test patch")
        self.assertIn("only to each verified", prompt)
        self.assertEqual(self.provenance.call_args.kwargs["tested"], _MERGE_SHA)
        self.assertEqual(self.provenance.call_args.kwargs["audit_path"], self.audit.path)

    def test_provenance_failure_blocks_review_and_is_audited(self):
        self.provenance.side_effect = ProvenanceError("Trusted audit is missing a published revision.")
        with self.assertRaisesRegex(ReviewAgentError, "blocked during provenance"):
            self.run_review()
        self.assertEqual(self.records()[-1]["step"], "provenance")
        self.assertEqual(self.records()[-1]["status"], "failed")
        self.codex.assert_not_called()
        self.publisher.submit_review.assert_not_called()

    def test_head_change_after_provenance_blocks_publication(self):
        self.github.get_pull_request.side_effect = [_PR, _PR, replace(_PR, head_sha="d" * 40)]
        with self.assertRaisesRegex(ReviewAgentError, "during verify"):
            self.run_review()
        self.provenance.assert_called_once()
        self.publisher.submit_review.assert_not_called()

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
        self.assertIn("assess the stated criterion and rationale", prompt)
        self.assertIn("preserve regressions, and cannot bypass results", prompt)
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
        changed = replace(_PR, head_sha="c" * 40)
        for snapshots, stage in (([_PR, changed], "diff"), ([_PR, _PR, changed], "verify")):
            with self.subTest(stage=stage), self.assertRaisesRegex(ReviewAgentError, f"during {stage}"):
                self.github.get_pull_request.side_effect = snapshots
                self.run_review()
        self.codex.assert_called_once()
        self.publisher.submit_review.assert_not_called()

    def test_failed_or_pending_latest_run_blocks_an_older_success(self):
        for status, conclusion, message, audited in (
            ("queued", None, "still running. Retry", "pending"),
            ("in_progress", None, "still running. Retry", "pending"),
            ("completed", "failure", "did not complete successfully", "failed"),
            ("completed", "cancelled", "did not complete successfully", "failed"),
        ):
            with self.subTest(status=status, conclusion=conclusion):
                latest = dict(self.ci_run, id=82, run_number=20, status=status, conclusion=conclusion)
                self.github.list_workflow_runs.return_value = [self.ci_run, latest]
                self.github.get_workflow_run.return_value = latest
                self.assert_ci_blocked(message)
                self.github.get_workflow_run.assert_called_with(82)
                audit = self.records()[-1]
                self.assertEqual((audit["run_id"], audit["status"]), (82, audited))
        self.github.list_workflow_jobs.assert_not_called()

    def test_unrelated_runs_are_not_accepted(self):
        for changes in (
            {"event": "workflow_dispatch"}, {"workflow_id": 45}, {"path": ".github/workflows/other.yml"},
            {"repository": {"id": 30, "full_name": self.github.repository}},
            {"head_sha": "c" * 40}, {"pull_requests": [{"number": 24}]},
        ):
            with self.subTest(changes=changes):
                self.github.list_workflow_runs.return_value = [dict(self.ci_run, **changes)]
                self.assert_ci_blocked("No trusted pull request CI run")
        self.github.get_workflow_run.assert_not_called()

    def test_unassociated_latest_run_cannot_fall_back_to_a_success(self):
        run = dict(self.ci_run, id=82, run_number=20, pull_requests=[])
        self.github.list_workflow_runs.return_value = [self.ci_run, run]
        self.github.get_workflow_run.return_value = run
        self.assert_ci_blocked("did not uniquely associate")

    def test_ci_gate_must_pass_for_selected_attempt(self):
        for jobs, message in (
            ([], "missing a unique CI Gate job"),
            ([dict(self.job, conclusion="failure")], "CI Gate did not complete successfully"),
            ([dict(self.job, run_attempt=1)], "job metadata does not match"),
        ):
            with self.subTest(jobs=jobs):
                self.github.list_workflow_jobs.return_value = jobs
                self.assert_ci_blocked(message)
        self.github.download_artifact.assert_not_called()

    def test_missing_expired_or_ambiguous_artifact_blocks_review(self):
        for artifacts, message in (
            ([], "missing a unique evidence artifact"),
            ([self.artifact, self.artifact], "missing a unique evidence artifact"),
            ([dict(self.artifact, expired=True)], "artifact has expired"),
            ([dict(self.artifact, expires_at="2000-01-01T00:00:00Z")], "artifact has expired"),
        ):
            with self.subTest(message=message):
                self.github.list_run_artifacts.return_value = artifacts
                self.assert_ci_blocked(message)
        self.github.download_artifact.assert_not_called()

    def test_report_requires_consistent_schema_run_and_commits(self):
        for values in (
            {"schema_version": True}, {"event": "workflow_dispatch"}, {"run_id": 82},
            {"run_attempt": 1}, {"pr_head_sha": "c" * 40}, {"tested_sha": _SHA},
            {"tested_sha": "d" * 40}, {"untrusted": "raw CI text"},
        ):
            with self.subTest(values=values):
                self.set_report(dict(self.report, **values))
                self.assert_ci_blocked("schema, run attempt, or commit identities do not match")

    def test_required_suite_feature_and_secret_results(self):
        for values, message in (
            ({"suites": {"static": "success"}}, "mandatory suites"),
            ({"feature_tests": {"outcome": "success", "result": "empty"}}, "required feature tests"),
            ({"feature_tests": {"outcome": "skipped", "result": "empty"}}, "required feature tests"),
            ({"secret_scan": {"outcome": "failure", "worktree": "detected", "history": "clean"}}, "clean worktree"),
        ):
            with self.subTest(values=values):
                self.set_report(dict(self.report, **values))
                self.assert_ci_blocked(message)

    def test_empty_feature_result_is_valid_for_a_test_only_change(self):
        self.github.get_pull_request_files.return_value = [_FEATURE_FILE]
        self.set_report(dict(self.report, feature_tests={"outcome": "success", "result": "empty"}))
        self.assertEqual(self.run_review(dry_run=True).verdict, "APPROVED")

    def test_malformed_or_oversized_archive_blocks_review(self):
        for payload, name in (
            ("{\"a\": 1, \"a\": 2}", "ci-test-report.json"),
            ("unparseable", "ci-test-report.json"),
            (" " * 16385, "ci-test-report.json"),
            (self.report, "../ci-test-report.json"),
        ):
            with self.subTest(name=name, size=len(payload)):
                self.set_report(payload, filename=name)
                self.assert_ci_blocked("malformed or oversized")
        self.set_archive(b"invalid archive")
        self.assert_ci_blocked("malformed or oversized")
        self.artifact["size_in_bytes"] = 256 * 1024 + 1
        self.assert_ci_blocked("empty or oversized")

    def test_archive_digest_and_run_link_are_verified(self):
        self.artifact["digest"] = "sha256:" + "f" * 64
        self.assert_ci_blocked("do not match GitHub's integrity")
        self.set_report(self.report)
        self.artifact["workflow_run"]["id"] = 82
        self.assert_ci_blocked("artifact metadata does not match")

    def test_pending_rerun_during_review_blocks_publication(self):
        latest = dict(self.ci_run, run_attempt=3, status="in_progress", conclusion=None)
        self.github.list_workflow_runs.side_effect = [[self.ci_run], [], [latest], []]
        self.github.get_workflow_run.side_effect = [self.ci_run, latest]
        with self.assertRaisesRegex(ReviewAgentError, "during ci_recheck.*still running"):
            self.run_review()
        self.codex.assert_called_once()
        self.app.assert_not_called()
        self.publisher.submit_review.assert_not_called()
        self.assertEqual(self.records()[-1]["run_attempt"], 3)

    def test_successful_rerun_during_review_requires_a_fresh_review(self):
        def rerun(*args, **kwargs):
            self.ci_run["run_attempt"] = 3
            self.set_report(dict(self.report, run_attempt=3))
            return _result(json.dumps(_APPROVED))

        self.codex.side_effect = rerun
        with self.assertRaisesRegex(ReviewAgentError, "during ci_recheck.*evidence changed"):
            self.run_review()
        self.app.assert_not_called()
        self.publisher.submit_review.assert_not_called()
        self.assertEqual(self.records()[-1]["run_attempt"], 3)

    def test_changed_head_after_final_ci_recheck_blocks_publication(self):
        self.github.get_pull_request.side_effect = [_PR, _PR, _PR, replace(_PR, head_sha="c" * 40)]
        with self.assertRaisesRegex(ReviewAgentError, "during ci_recheck"):
            self.run_review()
        self.codex.assert_called_once()
        self.publisher.submit_review.assert_not_called()

    def test_ci_permission_failure_does_not_leak_response_text(self):
        self.github.get_workflow.side_effect = GitHubError("untrusted raw response", 403)
        self.assert_ci_blocked("HTTP 403.*Actions read")
        self.assertNotIn("untrusted raw response", self.audit.path.read_text(encoding="utf-8"))

    def test_dry_run_audits_without_publishing_in_an_independent_workspace(self):
        def inspect(prompt, *, cwd, sandbox):
            self.assertEqual(sandbox, "read-only")
            self.assertFalse(cwd.is_relative_to(self.root))
            self.assertEqual(list(cwd.iterdir()), [])
            self.assertIn("Trusted review instructions", prompt)
            data = json.loads(prompt.split("Untrusted review data:\n", 1)[1])
            self.assertEqual(data["issue"]["acceptance_criteria_and_body"], _ISSUE.body)
            self.assertEqual(data["pull_request"]["body"], _PR.body)
            self.assertIn("+new", data["git_evidence"]["full_patch"])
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
