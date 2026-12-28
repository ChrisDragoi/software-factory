"""Test the issue workflow with mocked Git, GitHub and Codex."""

import base64
import hashlib
import io
import json
import os
import stat
import subprocess
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import UUID

from agents.coding_agent import CodingAgentError, CodingOutcome, _git, _validate_name, process_issue, run_coding
from agents.utils.contracts import (
    Candidate, Effect, FailureCode, InitialRequest, IssueIdentity, ReviewFeedback, RevisionRequest, digest,
)
from agents.utils.audit_logger import AuditLogger, CodingStep
from agents.utils.codex_runner import CodexResult, ExecutionError, run_codex
from agents.utils.github_client import GitHubError, Issue, PullRequest, PullRequestFile, PullRequestReview

_SHA = "a" * 40
_ATTEMPT = UUID("00000000-0000-4000-8000-000000000011")
_BRANCH = f"coding/issue-7-{_ATTEMPT.hex}"
_PUSH_URL = "https://github.com/owner/repo.git"
_FEATURE = {
    "path": "tests/website/features/test_issue_7.py",
    "content": "import unittest\nfrom pathlib import Path\n\n"
               "class IssueTests(unittest.TestCase):\n"
               "    def test_updated_page(self):\n"
               "        self.assertIn('updated', Path('website/index.html').read_text())\n",
}
def _proposal(changes, **fields):
    return CodexResult(0, 0.1, (
        {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps({"changes": changes, **fields})}},
        {"type": "turn.completed"},
    ), "", "", ())


_SUCCESS = _proposal([])


class CodingAgentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / "website").mkdir()
        (self.root / "website" / "index.html").write_bytes(b"original")
        (self.root / "agents" / "prompts").mkdir(parents=True)
        (self.root / "agents" / "prompts" / "coding.md").write_text("Trusted coding prompt", encoding="utf-8")
        (self.root / "AGENTS.md").write_bytes(b"Trusted instructions")
        self.github = Mock()
        self.github.get_issue.return_value = Issue(
            7, "Issue title", "Acceptance criteria: update the page", "open", ()
        )
        self.github.repository = "owner/repo"
        self.github.get_repository_id.return_value = 10
        self.github.get_branch_sha.side_effect = lambda branch: _SHA if branch == "main" else "b" * 40
        self.pull = PullRequest(12, "Title", "Closes #7", "open", _BRANCH, "main", "b" * 40,
                                None, 10, 10, "owner/repo", "owner/repo", _SHA)
        self.attempt = self.enterContext(patch("agents.coding_agent.uuid4", return_value=_ATTEMPT))
        def create(title, body, branch, base):
            self.github.get_pull_request.return_value = replace(self.pull, head_branch=branch)
            return self.github.get_pull_request.return_value

        self.github.create_pull_request.side_effect = create
        self.git = self.enterContext(patch("agents.coding_agent._git", side_effect=self.fake_git))
        self.codex = self.enterContext(patch("agents.coding_agent.run_codex", side_effect=self.generate))
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_REPOSITORY": "owner/repo", "GITHUB_TOKEN": "private-github",
            "UNRELATED_SECRET": "private-other", "OPENAI_API_KEY": "alternate-api-key",
            "CODEX_API_KEY": "dedicated-openai", "CODEX_ACCESS_TOKEN": "personal-access-token",
        }))
        self.audit = AuditLogger(self.root / "audit" / "local")

    def fake_git(self, root, hooks, *args):
        if args[0] == "symbolic-ref":
            return "refs/heads/main\n"
        if args[0] == "rev-parse":
            return _SHA + "\n"
        if args[:2] == ("worktree", "add"):
            product = Path(args[-2]) / "website"
            product.mkdir(parents=True)
            (product / "index.html").write_bytes(b"original")
        if args[0] == "rev-list":
            return f"{self.pull.head_sha} {_SHA}\n"
        if args[0] == "diff":
            self.assertEqual((root / "website" / "index.html").read_bytes(), b"updated")
            self.assertEqual((root / _FEATURE["path"]).read_text(), _FEATURE["content"])
            return f"website/index.html\0{_FEATURE['path']}\0"
        return ""

    def generate(self, prompt, *, cwd, sandbox):
        self.assertEqual({path.name for path in cwd.iterdir()}, {"website", "tests", "AGENTS.md"})
        self.assertEqual((cwd / "website" / "index.html").read_bytes(), b"original")
        self.assertEqual((cwd / "AGENTS.md").read_bytes(), b"Trusted instructions")
        self.assertFalse(cwd.is_relative_to(self.root))
        self.assertIn("Trusted coding prompt", prompt)
        self.assertIn("untrusted issue data", prompt)
        self.assertIn("Issue title", prompt)
        self.assertIn("Acceptance criteria: update the page", prompt)
        self.assertNotIn("private-", prompt)
        self.assertEqual(sandbox, "read-only")
        self.assertIn('"path": "website/index.html"', prompt)
        self.assertIn('"content": "original"', prompt)
        return _proposal([{"path": "website/index.html", "content": "updated"}, _FEATURE])


    def run_issue(self, *, dry_run=False, number=7):
        return process_issue(number, dry_run=dry_run, root=self.root, github=self.github, audit=self.audit)

    def records(self):
        return [json.loads(line) for line in self.audit.path.read_text(encoding="utf-8").splitlines()]

    def git_commands(self):
        return [call.args[2:] for call in self.git.call_args_list]

    def assert_no_publication(self):
        self.assertFalse({"worktree", "add", "commit", "push"} & {args[0] for args in self.git_commands()})
        self.github.create_pull_request.assert_not_called()
        self.assertEqual((self.root / "website" / "index.html").read_bytes(), b"original")

    def run_bound(self, *, dry_run=False):
        issue = IssueIdentity.from_issue(self.github.repository, 10, self.github.get_issue.return_value)
        return run_coding(InitialRequest(issue, _SHA, _ATTEMPT, dry_run),
                          root=self.root, github=self.github, audit=self.audit)

    def test_manual_cli_preserves_dry_run_and_no_change_exit_codes(self):
        from agents.coding_agent import main

        with patch("agents.coding_agent.process_issue", return_value=None) as process, patch("builtins.print"):
            self.assertEqual(main(["7"]), 0)
            process.assert_called_once_with(7, dry_run=False, revise_pr=None, fix_ci=False)
            self.assertEqual(main(["7", "--revise-pr", "12", "--fix-ci", "--dry-run"]), 0)
            process.assert_called_with(7, dry_run=True, revise_pr=12, fix_ci=True)
            process.side_effect = CodingAgentError("blocked")
            self.assertEqual(main(["7"]), 1)

    def test_typed_execution_usage_and_interruption(self):
        self.codex.side_effect = None
        for error, code in ((ExecutionError.TIMEOUT, FailureCode.TIMEOUT),
                            (ExecutionError.CANCELLED, FailureCode.CANCELLED)):
            with self.subTest(error=error):
                self.codex.return_value = CodexResult(
                    None, 2.5, ({"type": "turn.completed", "usage": {
                        "input_tokens": 23, "output_tokens": True, "cached_input_tokens": -1,
                    }},), "private-output", "", (error,),
                )
                result = self.run_bound()
                self.assertEqual(result.failure.code, code)
                self.assertEqual(result.execution.usage.input_tokens, 23)
                self.assertIsNone(result.execution.usage.output_tokens)
                self.assertIsNone(result.execution.usage.cached_input_tokens)
                self.assertFalse(result.execution.usage.complete)
                self.assertNotIn("private-output", repr(result))
                self.assert_no_publication()

    def test_bound_initial_confirmation_and_execution(self):
        result = self.run_bound()
        self.assertEqual(result.outcome, CodingOutcome.PR_CREATED)
        self.assertEqual(result.effect, Effect.REMOTE_CONFIRMED)
        self.assertEqual(result.candidate.head_sha, self.pull.head_sha)
        self.assertEqual(result.confirmed_sha, result.resulting_sha)
        self.assertEqual(result.previous_sha, _SHA)
        self.assertEqual(result.branch, _BRANCH)
        self.assertEqual(result.pr_number, 12)
        self.assertIsNone(result.failure)
        self.assertTrue(result.policy_digest)
        self.assertEqual(result.execution.execution_id,
                         next(e["execution_id"] for e in self.records() if "execution_id" in e))
        self.assertFalse(result.execution.usage.complete)
        self.assertIsNone(result.execution.usage.input_tokens)

    def test_dry_run_and_no_changes_are_distinct(self):
        self.assertEqual(self.run_bound(dry_run=True).outcome, CodingOutcome.VALIDATED_ONLY)
        self.codex.side_effect = None
        self.codex.return_value = _SUCCESS
        self.assertEqual(self.run_bound().outcome, CodingOutcome.NO_CHANGES)
        self.assert_no_publication()

    def test_policy_and_validation_failures(self):
        self.codex.side_effect = None
        for proposal, code in (
            (_proposal([{"path": "agents/config.py", "content": "x"}]), FailureCode.POLICY),
            (_proposal([{"content": "x"}]), FailureCode.VALIDATION),
        ):
            with self.subTest(code=code):
                self.codex.return_value = proposal
                result = self.run_bound()
                self.assertEqual(result.failure.code, code)
                self.assertEqual(result.failure.stage, "validation")
                self.assertEqual(result.effect, Effect.NONE)
                self.assert_no_publication()

    def test_changed_issue_before_push_blocks_publication(self):
        issue = self.github.get_issue.return_value
        self.github.get_issue.side_effect = [issue, replace(issue, body="different criteria")]
        result = self.run_bound()
        self.assertEqual(result.failure.code, FailureCode.STALE)
        self.assertEqual(result.effect, Effect.LOCAL_ONLY)
        self.assertNotIn("push", [cmd[0] for cmd in self.git_commands()])

    def test_ambiguous_pr_write_keeps_confirmed_branch(self):
        self.github.create_pull_request.side_effect = TimeoutError("sensitive")
        result = self.run_bound()
        self.assertEqual(result.failure.code, FailureCode.REMOTE_UNKNOWN)
        self.assertEqual(result.effect, Effect.REMOTE_UNKNOWN)
        self.assertEqual(result.confirmed_sha, self.pull.head_sha)
        self.assertIsNone(result.pr_number)
        self.assertNotIn("sensitive", repr(result))

    def test_cleanup_failure_keeps_confirmed_pr(self):
        def fail_cleanup(root, hooks, *args):
            if args[:2] == ("worktree", "remove"):
                raise CodingAgentError("cleanup failed")
            return self.fake_git(root, hooks, *args)

        self.git.side_effect = fail_cleanup
        result = self.run_bound()
        self.assertEqual(result.effect, Effect.REMOTE_CONFIRMED)
        self.assertEqual(result.candidate.pr_number, 12)
        self.assertEqual(result.failure.stage, "cleanup")
        self.github.create_pull_request.assert_called_once()

    def test_success_and_pull_request(self):
        self.assertEqual(self.run_issue(), self.pull)
        self.assertEqual(self.github.get_issue.call_count, 3)
        self.assertIn(("add", "-A", "--", "tests/website/features", "website"), self.git_commands())
        self.assertIn(("commit", "-m", "Implement website issue #7"), self.git_commands())
        self.assertIn(
            ("push", "--no-follow-tags", "--recurse-submodules=no", _PUSH_URL, f"HEAD:refs/heads/{_BRANCH}"),
            self.git_commands(),
        )
        title, body, head, base = self.github.create_pull_request.call_args.args
        self.assertEqual((title, head, base), ("Implement website issue #7", _BRANCH, "main"))
        self.assertIn("Closes #7", body)
        self.assertIn("Tests performed", body)
        self.assertEqual((self.root / "website" / "index.html").read_bytes(), b"original")
        self.assertEqual([entry["step"] for entry in self.records() if "step" in entry], [
            "preflight", "issue", "workspace", "codex", "validation", "branch", "commit",
            "push", "pull_request", "cleanup", "complete",
        ])

    def test_reprocessing_allocates_a_new_issue_branch(self):
        retry = UUID("00000000-0000-4000-8000-000000000012")
        self.attempt.side_effect = [_ATTEMPT, retry]
        old_branches = {"coding/issue-7"}
        pushed = []

        def track_branches(root, hooks, *args):
            if args[:2] == ("worktree", "add"):
                self.assertNotIn(args[3], old_branches)
                old_branches.add(args[3])
            if args[0] == "push":
                self.assertFalse(any(arg.startswith("--force") for arg in args))
                self.assertNotIn("--delete", args)
                pushed.append(args[-1])
            return self.fake_git(root, hooks, *args)

        self.git.side_effect = track_branches
        self.run_issue()
        self.run_issue()
        self.assertEqual(pushed, [
            f"HEAD:refs/heads/{_BRANCH}", f"HEAD:refs/heads/coding/issue-7-{retry.hex}",
        ])
        self.assertIn("coding/issue-7", old_branches)
        self.assertEqual(self.github.create_pull_request.call_count, 2)

    def test_non_main_base_is_rejected_including_dry_run(self):
        def feature_branch(root, hooks, *args):
            if args[0] == "symbolic-ref":
                return "refs/heads/feature/main\n"
            return self.fake_git(root, hooks, *args)

        self.git.side_effect = feature_branch
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run), self.assertRaisesRegex(CodingAgentError, "during preflight"):
                self.run_issue(dry_run=dry_run)
        self.codex.assert_not_called()
        self.github.get_issue.assert_not_called()
        self.assert_no_publication()

    def test_coding_does_not_require_an_api_key(self):
        with patch.dict(os.environ, {"CODEX_API_KEY": "", "OPENAI_API_KEY": ""}):
            self.assertIsNone(self.run_issue(dry_run=True))
        self.codex.assert_called_once()
        self.assert_no_publication()
        self.assertEqual(self.records()[-1]["status"], "validated")

    def test_dry_run_executes_and_validates_without_publication(self):
        self.assertIsNone(self.run_issue(dry_run=True))
        self.codex.assert_called_once()
        self.assert_no_publication()
        self.assertEqual(self.records()[-1]["status"], "validated")
        self.assertTrue(self.records()[-1]["dry_run"])

    def test_invalid_issue_number_stops_before_git(self):
        for number in (0, True, -1, 2**63):
            with self.subTest(number=number), self.assertRaisesRegex(CodingAgentError, "positive"):
                self.run_issue(number=number)
        self.git.assert_not_called()
        self.github.get_issue.assert_not_called()

    def test_closed_issue_stops_before_codex(self):
        self.github.get_issue.return_value = Issue(7, "Title", None, "closed", ())
        with self.assertRaisesRegex(CodingAgentError, "during issue"):
            self.run_issue()
        self.codex.assert_not_called()
        self.assert_no_publication()
        self.assertEqual(self.records()[-1]["status"], "failed")

    def test_missing_issue(self):
        self.github.get_issue.side_effect = GitHubError("private-github", 404)
        with self.assertRaisesRegex(CodingAgentError, "^Coding Agent failed during issue$"):
            self.run_issue()
        self.codex.assert_not_called()
        self.assert_no_publication()

    def test_codex_failure_is_audited_without_raw_output(self):
        self.codex.side_effect = None
        self.codex.return_value = CodexResult(
            1, 0.1, (), "raw private-github", "permission denied raw private-other",
            (ExecutionError.NONZERO_EXIT,),
        )
        with self.assertRaisesRegex(CodingAgentError, "during codex"):
            self.run_issue()
        self.assert_no_publication()
        self.assertIn("permission_denied", self.records()[-2]["security_failures"])
        self.assertEqual(self.records()[-1]["status"], "failed")
        self.assertNotIn("private-", self.audit.path.read_text(encoding="utf-8"))

    def test_dirty_checkout_stops_before_issue_fetch(self):
        self.git.side_effect = None
        self.git.return_value = " M website/index.html\n"
        with self.assertRaisesRegex(CodingAgentError, "during preflight"):
            self.run_issue()
        self.github.get_issue.assert_not_called()
        self.codex.assert_not_called()
        self.assert_no_publication()

    def test_audit_failure_stops_processing_with_a_safe_error(self):
        with patch.object(self.audit, "record_coding_step", side_effect=OSError("private-other")):
            with self.assertRaisesRegex(CodingAgentError, "^Coding Agent failed during preflight; audit log unavailable$"):
                self.run_issue()
        self.github.get_issue.assert_not_called()
        self.assert_no_publication()

    def test_no_generated_changes(self):
        self.codex.side_effect = None
        self.codex.return_value = _SUCCESS
        self.assertIsNone(self.run_issue())
        self.assert_no_publication()
        self.assertEqual(self.records()[-1]["status"], "no_changes")

    def test_unauthorized_changes_are_rejected(self):
        for name in ("outside.txt", "AGENTS.md", "website/.git", "website/.GIT/config",
                     "website/.gitattributes", "website/.env", "tests/run_ci_suite.py",
                     "tests/website/test_static.py", "tests/website/features/test_issue_7.py"):
            with self.subTest(name=name):
                def mutate(prompt, *, cwd, **options):
                    target = cwd / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(b"unsafe")
                    return _SUCCESS

                self.codex.side_effect = mutate
                with self.assertRaisesRegex(CodingAgentError, "during validation"):
                    self.run_issue()
        self.assert_no_publication()

    def test_rejects_invalid_model_proposals_without_publishing(self):
        self.codex.side_effect = None
        for changes in (
            [{"path": "website/../escaped", "content": "unsafe"}],
            [{"path": "outside.txt", "content": "unsafe"}],
            [{"path": "website/index.html", "content": "updated"}],
            *(
                [_FEATURE, {"path": path, "content": "unsafe"}]
                for path in (
                    "tests/website/test_browser.py", "tests/website/test_static.py",
                    "tests/test_coding_agent.py", "tests/run_ci_suite.py",
                    "tests/website/features/../test_static.py", "tests/website/FEATURES/test_7.py",
                    ".github/workflows/ci.yml", "agents/prompts/review.md",
                    "security/policy.txt", "requirements-ci.txt",
                )
            ),
            [{"path": "website/.git/config", "content": "unsafe"}],
            [{"path": "website/index.html", "delete": False}],
            [{"path": "website/index.html", "content": "x", "command": "some command"}],
            [{"path": "website/index.html", "content": "x"}, {"path": "website/INDEX.html", "content": "y"}],
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(CodingAgentError, "during validation"):
                self.codex.return_value = _proposal(changes)
                self.run_issue()
        self.assert_no_publication()

    def test_validates_additions_and_deletions_in_dry_run(self):
        self.codex.side_effect = None
        self.codex.return_value = _proposal([
            {"path": "website/index.html", "delete": True},
            {"path": "website/assets/new.txt", "content": "new file"},
            _FEATURE,
        ])
        self.run_issue(dry_run=True)
        self.assert_no_publication()
        self.assertEqual(self.records()[-1]["status"], "validated")

    def test_existing_feature_coverage_is_included_in_coding_context(self):
        existing = self.root / "tests/website/features/test_earlier.py"
        existing.parent.mkdir(parents=True)
        existing.write_text("# Earlier feature regression", encoding="utf-8")
        self.run_issue(dry_run=True)
        prompt = self.codex.call_args.args[0]
        self.assertIn('"feature_test_files"', prompt)
        self.assertIn('"path": "tests/website/features/test_earlier.py"', prompt)
        self.assertIn("# Earlier feature regression", prompt)
        self.assert_no_publication()

    def test_symbolic_link_is_rejected_without_following_it(self):
        lstat = Path.lstat

        def lstat_with_symlink(path):
            if path.name == "link":
                return Mock(st_mode=stat.S_IFLNK)
            return lstat(path)

        def mutate(prompt, *, cwd, **options):
            (cwd / "website" / "link").write_bytes(b"mocked link")
            return _SUCCESS

        self.codex.side_effect = mutate
        with patch.object(Path, "lstat", lstat_with_symlink):
            with self.assertRaisesRegex(CodingAgentError, "during validation"):
                self.run_issue(dry_run=True)
        self.assert_no_publication()

    def test_parent_traversal_and_bare_git_repositories_are_rejected(self):
        def mutate(prompt, *, cwd, **options):
            (cwd / "../escaped").write_bytes(b"unsafe")
            return _SUCCESS

        def nested_repository(prompt, *, cwd, **options):
            bare = cwd / "website" / "nested"
            (bare / "refs").mkdir(parents=True)
            (bare / "objects").mkdir()
            (bare / "HEAD").write_bytes(b"ref: refs/heads/main")
            return _SUCCESS

        for change in (mutate, nested_repository):
            self.codex.side_effect = change
            with self.assertRaisesRegex(CodingAgentError, "during validation"):
                self.run_issue(dry_run=True)
        self.assert_no_publication()

    def test_path_traversal_and_windows_aliases_are_rejected(self):
        for name in ("..", ".", "../escape", "/root", "C:stream", "folder\\file", "CON.txt", "git~1"):
            with self.subTest(name=name), self.assertRaises(CodingAgentError):
                _validate_name(name)

    def test_failed_push_does_not_open_pr(self):
        def fail_push(root, hooks, *args):
            if args[0] == "push":
                raise CodingAgentError("private-github")
            return self.fake_git(root, hooks, *args)

        self.git.side_effect = fail_push
        with self.assertRaisesRegex(CodingAgentError, "^Coding Agent failed during push$"):
            self.run_issue()
        self.github.create_pull_request.assert_not_called()
        self.assertEqual(("worktree", "remove", "--force"), self.git_commands()[-1][:3])
        self.assertEqual(self.records()[-1]["step"], "push")

    def test_failed_pull_request_is_audited_and_worktree_removed(self):
        self.github.create_pull_request.side_effect = GitHubError("private-github", 422)
        with self.assertRaisesRegex(CodingAgentError, "^Coding Agent failed during pull_request$"):
            self.run_issue()
        self.assertEqual(("worktree", "remove", "--force"), self.git_commands()[-1][:3])
        self.assertEqual(self.records()[-1]["step"], "pull_request")


class RevisionTests(unittest.TestCase):
    def test_ci_recovery_can_invoke_existing_literal_browser_probe(self):
        self.configure_failed_ci()

        assertion = "        self.assertEqual(self.display(), 8)"
        source = (
            "() => { window.initialScheme = "
            "getComputedStyle(document.documentElement).colorScheme; }"
        )

        for argument in ("", "script="):
            with self.subTest(argument=argument):
                probe = (
                    f"        self.context.add_init_script("
                    f"{argument}{source!r})"
                )

                previous = self.feature_content

                self.feature_content = previous.replace(
                    assertion, f"{probe}\n{assertion}"
                )

                self.codex.side_effect = None

                invoked = self.feature_content.replace(
                    repr(source), repr(f"({source})()")
                )

                self.codex.return_value = _proposal([
                    self.repair(invoked)
                ])

                self.assertIsNone(
                    self.revise(fix_ci=True, dry_run=True)
                )

                self.assert_no_publication()

                for invalid in (
                        invoked.replace(
                            "getComputedStyle(document.documentElement).colorScheme",
                            '"dark"'
                        ),
                        self.feature_content.replace(probe + "\n", ""),
                        invoked.replace(
                            "self.context.add_init_script",
                            "self.page.add_init_script"
                        ),
                        self.feature_content.replace(
                            probe, f"{probe}\n{probe}"
                        ),
                ):
                    self.codex.return_value = _proposal([
                        self.repair(invalid)
                    ])

                    with self.assertRaisesRegex(
                            CodingAgentError,
                            "may not add or rewrite browser initialization scripts"
                    ):
                        self.revise(fix_ci=True, dry_run=True)

                    self.assert_no_publication()

                self.feature_content = previous

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / "agents/prompts").mkdir(parents=True)
        (self.root / "agents/prompts/coding.md").write_text("Trusted coding prompt", encoding="utf-8")
        (self.root / "AGENTS.md").write_text("Trusted agent rules", encoding="utf-8")
        self.git = self.enterContext(patch("agents.coding_agent._git", side_effect=self.fake_git))
        self.codex = self.enterContext(patch("agents.coding_agent.run_codex", side_effect=self.generate))
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_REPOSITORY": "owner/repo", "GITHUB_TOKEN": "synthetic-token",
            "GITHUB_REVIEW_BOT_ID": "17", "GITHUB_APP_PRIVATE_KEY_PATH": "mock-pem-path",
        }))
        self.pr_sha = "b" * 40
        self.new_sha = "c" * 40
        self.pr = PullRequest(
            12, "Existing PR", "Closes #7\n\nOriginal description", "open", _BRANCH, "main", self.pr_sha,
            None, 10, 10, "owner/repo", "owner/repo",
        )
        self.review = PullRequestReview(
            29, "CHANGES_REQUESTED", self.pr_sha,
            "    Finding: Missing state announcement\n    Recommended fix: Preserve existing coverage",
            17, "Bot",
        )
        self.github = Mock()
        self.github.repository = "owner/repo"
        self.github.get_repository_id.return_value = 10
        self.github.get_issue.return_value = Issue(7, "Ticket", "Acceptance criteria: visible status", "open", ())
        self.github.get_pull_request.return_value = self.pr
        self.github.list_pull_request_reviews.return_value = [self.review]
        self.github.get_pull_request_files.return_value = [
            PullRequestFile("website/index.html", "modified", 1, 1, 2, "@@ -1 +1 @@\n-old\n+new", None),
        ]
        self.audit = AuditLogger(self.root / "audit")
        self.feature_content = None
        self.base_feature_entries = {}
        self.expected_paths = ["website/index.html", _FEATURE["path"]]

    def fake_git(self, root, hooks, *args, pre_push=None):
        command = args[0]
        if command == "symbolic-ref":
            return "refs/heads/main\n"
        if command == "fetch":
            self.fetched_base = args[-1] == "refs/heads/main"
        if command == "rev-parse" and args[-1] == "FETCH_HEAD" and self.fetched_base:
            return "e" * 40 + "\n"
        if command == "merge-base" and args[1] == "--all":
            self.assertEqual(args[2:], ("e" * 40, self.pr_sha))
            return _SHA + "\n"
        if command == "ls-tree":
            self.assertEqual(args[1:4], ("-r", "--name-only", "-z"))
            return self.base_feature_entries.get(args[4], "")
        if command == "rev-parse":
            return (_SHA if root == self.root else self.pr_sha) + "\n"
        if command == "checkout":
            self.assertEqual(args, ("checkout", "--detach", self.pr_sha))
            (root / "website").mkdir()
            (root / "website/index.html").write_bytes(b"existing pull request content")
            if self.feature_content is not None:
                feature = root / _FEATURE["path"]
                feature.parent.mkdir(parents=True)
                feature.write_text(self.feature_content, encoding="utf-8")
        if command == "config" and args[1] == "--get":
            return {"user.name": "Fixture", "user.email": "fixture@example.invalid"}[args[2]] + "\n"
        if command == "diff":
            self.assertEqual((root / "website/index.html").read_bytes(), b"revised")
            self.assertTrue((root / _FEATURE["path"]).is_file())
            return "\0".join(self.expected_paths) + "\0"
        if command == "rev-list":
            return f"{self.new_sha} {self.pr_sha}\n"
        if command == "push":
            self.assertEqual(pre_push, (hooks / "pre-push").read_bytes())
            self.assertIn(self.pr_sha.encode(), pre_push)
            self.assertIn(self.new_sha.encode(), pre_push)
            self.github.get_pull_request.return_value = replace(self.pr, head_sha=self.new_sha, merge_commit_sha=None)
        return ""

    def generate(self, prompt, *, cwd, sandbox):
        self.assertIn("visible status", prompt)
        self.assertIn("existing pull request content", prompt)
        self.assertIn("Missing state announcement", prompt)
        self.assertIn(self.pr_sha, prompt)
        self.assertIn("untrusted", prompt)
        self.assertNotIn("synthetic-token", prompt)
        self.assertNotIn("mock-pem-path", prompt)
        self.assertFalse(cwd.is_relative_to(self.root))
        self.assertFalse((cwd / ".git").exists())
        self.assertEqual(sandbox, "read-only")
        return _proposal([{"path": "website/index.html", "content": "revised"}, _FEATURE])

    def revise(self, *, dry_run=False, fix_ci=False):
        return process_issue(
            7, revise_pr=12, dry_run=dry_run, fix_ci=fix_ci, root=self.root, github=self.github, audit=self.audit,
        )

    def commands(self):
        return [call.args[2:] for call in self.git.call_args_list]

    def final_audit(self):
        return json.loads(self.audit.path.read_text(encoding="utf-8").splitlines()[-1])

    def assert_no_publication(self):
        self.github.create_pull_request.assert_not_called()
        self.assertNotIn("push", [args[0] for args in self.commands()])

    def bound_revision(self):
        self.pr = replace(self.pr, base_sha=_SHA)
        self.github.get_pull_request.return_value = self.pr
        identity = IssueIdentity.from_issue(self.github.repository, 10, self.github.get_issue.return_value)
        return RevisionRequest(Candidate.from_pr(identity, self.pr),
                               ReviewFeedback(self.review.id, 17, digest(self.review.body)))

    def test_recovery_requires_exact_failed_attempt(self):
        from agents.utils.ci_recovery import verify_failed_ci

        request = self.bound_revision()
        self.pr = replace(self.pr, base_sha="e" * 40)
        self.configure_failed_ci()
        candidate = Candidate.from_pr(request.candidate.issue, self.pr)
        authority = verify_failed_ci(self.github, self.pr, {})
        request = replace(request, candidate=candidate, authority=replace(authority, run_attempt=3))
        result = run_coding(request, root=self.root, github=self.github, audit=self.audit)
        self.assertEqual(result.failure.code, FailureCode.STALE)
        self.github.download_step_log.assert_not_called()
        self.codex.assert_not_called()
        self.assert_no_publication()

    def test_revision_confirms_remote_head(self):
        request = self.bound_revision()
        result = run_coding(request, root=self.root, github=self.github, audit=self.audit)
        self.assertEqual(result.outcome, CodingOutcome.REVISION_PUSHED)
        self.assertEqual(result.confirmed_sha, self.new_sha)
        self.assertEqual(result.previous_sha, self.pr_sha)
        self.assertEqual(result.effect, Effect.REMOTE_CONFIRMED)
        self.assertEqual(result.authority, request.authority)
        self.assertEqual(result.attempt_id, self.final_audit()["revision_attempt_id"])

    def test_revision_rejects_substituted_feedback_or_candidate(self):
        request = self.bound_revision()
        for changed in (
            replace(request, authority=replace(request.authority, review_id=30)),
            replace(request, authority=replace(request.authority, body_digest=digest("new"))),
            replace(request, candidate=replace(request.candidate, head_sha="d" * 40)),
            replace(request, candidate=replace(request.candidate, base_sha="e" * 40)),
        ):
            with self.subTest(changed=changed):
                result = run_coding(changed, root=self.root, github=self.github, audit=self.audit)
                self.assertEqual(result.failure.code, FailureCode.STALE)
                self.assert_no_publication()
        self.codex.assert_not_called()

    def test_revision_needs_readback_after_push(self):
        request = self.bound_revision()
        self.github.get_pull_request.side_effect = [self.pr, self.pr, self.pr]
        result = run_coding(request, root=self.root, github=self.github, audit=self.audit)
        self.assertEqual(result.effect, Effect.REMOTE_UNKNOWN)
        self.assertEqual(result.failure.code, FailureCode.REMOTE_UNKNOWN)
        self.assertEqual(result.resulting_sha, self.new_sha)
        self.assertIsNone(result.confirmed_sha)
        self.assertEqual(self.commands()[-1][0], "push")

    def test_revision_pushes_to_existing_pr_branch_without_force(self):
        self.assertEqual(self.revise(), replace(self.pr, head_sha=self.new_sha))
        self.assertEqual(self.github.get_issue.call_count, 2)
        self.assertEqual(self.github.get_pull_request.call_count, 3)
        self.assertEqual(self.github.list_pull_request_reviews.call_count, 2)
        commands = self.commands()
        self.assertIn(("fetch", "--no-tags", "--no-recurse-submodules", _PUSH_URL, f"refs/heads/{_BRANCH}"), commands)
        self.assertIn(("push", "--no-follow-tags", "--recurse-submodules=no", _PUSH_URL, f"HEAD:refs/heads/{_BRANCH}"), commands)
        self.assertFalse({"worktree", "branch"} & {args[0] for args in commands})
        self.assertFalse(any(arg.startswith("--force") for command in commands for arg in command))
        self.github.create_pull_request.assert_not_called()
        last = self.final_audit()
        self.assertEqual(last["issue_number"], 7)
        self.assertEqual(last["pr_number"], 12)
        self.assertEqual(last["review_id"], 29)
        self.assertEqual(last["previous_commit_sha"], self.pr_sha)
        self.assertEqual(last["resulting_commit_sha"], self.new_sha)
        self.assertEqual(last["status"], "succeeded")
        self.assertEqual(last["action"], "revise_pull_request")
        self.assertTrue(last["revision_attempt_id"])
        self.assertNotIn("Missing state announcement", self.audit.path.read_text(encoding="utf-8"))

    def test_dry_run_fetches_and_validates_without_committing_or_pushing(self):
        self.assertIsNone(self.revise(dry_run=True))
        self.codex.assert_called_once()
        self.assert_no_publication()
        self.assertFalse(any(args[0] == "commit" for args in self.commands()))
        self.assertEqual(self.final_audit()["status"], "validated")
        self.assertNotIn("resulting_commit_sha", self.final_audit())

    def test_invalid_pull_requests_block_before_checkout_or_codex(self):
        for change in (
            {"state": "closed"}, {"base_branch": "release"}, {"number": 13},
            {"head_repository": "fork/repo"}, {"head_repository_id": 11},
            {"base_repository": "elsewhere/repo"}, {"head_sha": "invalid"},
            {"head_branch": _BRANCH.replace("issue-7", "issue-8")},
            {"body": "Closes #8"},
        ):
            with self.subTest(change=change), self.assertRaisesRegex(CodingAgentError, "during feedback"):
                self.github.get_pull_request.return_value = replace(self.pr, **change)
                self.revise()
        self.codex.assert_not_called()
        self.assertFalse(any(args[0] == "fetch" for args in self.commands()))
        self.assert_no_publication()

    def test_missing_untrusted_and_non_actionable_feedback_blocks_revision(self):
        for reviews, reason in (
            ([], "No outstanding"),
            ([replace(self.review, reviewer_id=18)], "No outstanding"),
            ([replace(self.review, reviewer_type="User")], "No outstanding"),
            ([replace(self.review, body="Unstructured request")], "actionable feedback"),
            ([self.review, replace(self.review, id=30, state="APPROVED")], "No outstanding"),
            ([self.review, replace(self.review, id=30, state="DISMISSED")], "No outstanding"),
        ):
            with self.subTest(reviews=reviews), self.assertRaisesRegex(CodingAgentError, reason):
                self.github.list_pull_request_reviews.return_value = reviews
                self.revise()
        self.codex.assert_not_called()
        self.assert_no_publication()

    def test_older_trusted_review_is_not_used_for_current_head(self):
        self.github.list_pull_request_reviews.return_value = [
            self.review, replace(self.review, id=30, commit_sha=_SHA),
        ]
        with self.assertRaisesRegex(CodingAgentError, "does not cover the current"):
            self.revise()
        self.assertEqual(self.final_audit()["review_id"], 30)
        self.assertEqual(self.final_audit()["previous_commit_sha"], self.pr_sha)
        self.codex.assert_not_called()
        self.assert_no_publication()

    def test_untrusted_latest_review_does_not_override_the_trusted_feedback(self):
        self.github.list_pull_request_reviews.return_value = [
            self.review, replace(self.review, id=30, reviewer_id=18, state="APPROVED"),
        ]
        self.revise(dry_run=True)
        self.assertEqual(self.final_audit()["review_id"], 29)

    def test_unauthorized_paths_in_pr_or_revision_are_rejected(self):
        files = self.github.get_pull_request_files.return_value
        self.github.get_pull_request_files.return_value = [replace(files[0], filename=".github/workflows/ci.yml")]
        with self.assertRaisesRegex(CodingAgentError, "unauthorized"):
            self.revise()
        self.codex.assert_not_called()
        self.github.get_pull_request_files.return_value = files
        self.codex.side_effect = None
        self.codex.return_value = _proposal([
            {"path": "tests/website/test_browser.py", "content": "protected"},
        ])
        with self.assertRaisesRegex(CodingAgentError, "during validation"):
            self.revise()
        self.assert_no_publication()

    def test_initial_fetch_must_match_reviewed_head(self):
        def changed_remote(root, hooks, *args, **kwargs):
            if args[:2] == ("rev-parse", "--verify") and args[-1] == "FETCH_HEAD":
                return _SHA + "\n"
            return self.fake_git(root, hooks, *args, **kwargs)
        self.git.side_effect = changed_remote
        with self.assertRaisesRegex(CodingAgentError, "changed before checkout"):
            self.revise()
        self.codex.assert_not_called()
        self.assert_no_publication()

    def test_concurrent_pr_head_change_stops_push(self):
        self.github.get_pull_request.side_effect = [self.pr, replace(self.pr, head_sha="d" * 40)]
        with self.assertRaisesRegex(CodingAgentError, "head changed while revising"):
            self.revise()
        self.assert_no_publication()
        self.assertEqual(self.final_audit()["status"], "failed")
        self.assertEqual(self.final_audit()["resulting_commit_sha"], self.new_sha)

    def test_dismissed_review_stops_push(self):
        self.github.list_pull_request_reviews.side_effect = [
            [self.review], [replace(self.review, state="DISMISSED")],
        ]
        with self.assertRaisesRegex(CodingAgentError, "No outstanding"):
            self.revise()
        self.assert_no_publication()

    def test_transport_rejection_never_retries_or_creates_pr(self):
        def rejected(root, hooks, *args, **kwargs):
            result = self.fake_git(root, hooks, *args, **kwargs)
            if args[0] == "push":
                raise CodingAgentError("synthetic remote race")
            return result
        self.git.side_effect = rejected
        with self.assertRaisesRegex(CodingAgentError, "remote branch changed"):
            self.revise()
        self.assertEqual(sum(call[0] == "push" for call in self.commands()), 1)
        self.github.create_pull_request.assert_not_called()
        self.assertEqual(self.final_audit()["status"], "failed")


    def configure_failed_ci(self):
        merge_sha = "e" * 40
        self.pr = replace(self.pr, merge_commit_sha=merge_sha)
        self.github.get_pull_request.return_value = self.pr
        self.github.repository = "owner/repo"
        path = ".github/workflows/ci.yml"
        self.github.get_workflow.return_value = {"id": 31, "path": path, "state": "active"}
        self.ci_run = {
            "id": 81, "run_number": 19, "run_attempt": 2, "workflow_id": 31, "event": "pull_request",
            "path": path, "head_sha": self.pr_sha, "status": "completed", "conclusion": "failure",
            "repository": {"id": 10, "full_name": "owner/repo"}, "head_repository": {"id": 10},
            "pull_requests": [{
                "number": 12, "head": {"sha": self.pr_sha, "ref": _BRANCH, "repo": {"id": 10}},
                "base": {"ref": "main", "repo": {"id": 10}},
            }],
        }
        self.github.list_workflow_runs.return_value = [self.ci_run]
        self.github.get_workflow_run.return_value = self.ci_run
        self.job = {
            "id": 91, "name": "CI Gate", "run_id": 81, "head_sha": self.pr_sha,
            "status": "completed", "conclusion": "failure",
            "steps": [
                {"name": name, "number": index, "status": "completed", "conclusion": conclusion}
                for index, (name, conclusion) in enumerate((
                    ("Run infrastructure unit tests", "success"),
                    ("Run static website tests", "success"),
                    ("Run Chromium tests", "success"),
                    ("Run isolated feature tests", "failure"),
                    ("Write test report", "failure"),
                    ("Publish test report", "success"),
                ), 1)
            ],
        }
        self.github.list_workflow_jobs.return_value = [self.job]
        self.ci_report = {
            "schema_version": 1, "event": "pull_request", "run_id": 81, "run_attempt": 2,
            "pr_head_sha": self.pr_sha, "tested_sha": merge_sha,
            "suites": {"infrastructure": "success", "static": "success", "browser": "success"},
            "feature_tests": {"outcome": "failure", "result": "failure"},
            "secret_scan": {"outcome": "success", "worktree": "clean", "history": "clean"},
        }
        self.set_failed_report(self.ci_report)
        self.github.download_step_log.return_value = (
            f'FAIL: test_display\n  File "/repo/{_FEATURE["path"]}", line 5, in test_display\n'
            'AssertionError: expected 8, got 4 synthetic-token https://example.invalid/signed-segment\n'
            'unrelated env: should-not-reach-codex\n'
        ).encode()
        self.feature_content = (
            "import unittest\n\nclass Feature(unittest.TestCase):\n"
            "    def test_display(self):\n        self.assertEqual(self.display(), 8)\n"
        )

    def set_failed_report(self, report):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("ci-test-report.json", json.dumps(report))
        raw = stream.getvalue()
        self.github.list_run_artifacts.return_value = [{
            "id": 101, "name": f"ci-test-report-{self.pr_sha}", "expired": False, "size_in_bytes": len(raw),
            "expires_at": "2099-01-01T00:00:00Z", "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
        }]
        self.github.download_artifact.return_value = raw

    def test_ci_recovery_pushes_product_only_fix_with_relevant_previous_review(self):
        self.configure_failed_ci()
        stale = replace(self.review, commit_sha=_SHA)
        self.github.list_pull_request_reviews.return_value = [stale]
        self.expected_paths = ["website/index.html"]

        def generate(prompt, **kwargs):
            self.assertIn("Missing state announcement", prompt)
            self.assertIn("expected 8, got 4", prompt)
            self.assertIn("Investigate the failed CI assertions", prompt)
            self.assertNotIn("synthetic-token", prompt)
            self.assertNotIn("signed-segment", prompt)
            self.assertNotIn("should-not-reach-codex", prompt)
            return _proposal([{"path": "website/index.html", "content": "revised"}])

        self.codex.side_effect = generate
        self.assertEqual(self.revise(fix_ci=True).head_sha, self.new_sha)
        self.github.download_step_log.assert_called_once_with(91, 4)
        self.assertIn(("merge-base", "--is-ancestor", _SHA, self.pr_sha), self.commands())
        self.github.create_pull_request.assert_not_called()
        audit = self.final_audit()
        self.assertEqual(
            [audit[key] for key in ("run_id", "run_attempt", "pr_number", "issue_number",
                                    "previous_commit_sha", "resulting_commit_sha", "status")],
            [81, 2, 12, 7, self.pr_sha, self.new_sha, "succeeded"],
        )
        self.assertNotIn("expected 8", self.audit.path.read_text(encoding="utf-8"))

    def repair(self, content, path=_FEATURE["path"]):
        justification = "# CI repair: criterion: visible status; rationale: observe the real status after interaction"
        return {"path": path, "content": f"{justification}\n{content}"}

    def test_ci_dry_run_can_repair_setup_selector_interaction_and_assertion(self):
        self.configure_failed_ci()
        self.github.list_pull_request_reviews.return_value = []
        self.codex.side_effect = None
        revised_test = (
            "import unittest\nfrom playwright.sync_api import expect, sync_playwright\n\n"
            "class Feature(unittest.TestCase):\n"
            "    def setUp(self):\n"
            "        playwright = self.enterContext(sync_playwright())\n"
            "        self.page = playwright.chromium.launch().new_page()\n"
            "        self.page.goto('http://127.0.0.1:8000')\n"
            "    def test_display(self):\n"
            "        self.page.get_by_role('button', name='Calculate').click()\n"
            "        expect(self.page.get_by_role('status')).to_have_text('4', timeout=2000)\n"
        )

        def generate(prompt, **kwargs):
            self.assertIn(f'"pr_introduced_feature_modules": ["{_FEATURE["path"]}"]', prompt)
            return _proposal([
                self.repair(revised_test),
                self.repair(revised_test.replace("test_display", "test_clear_status"),
                            "tests/website/features/test_issue_7_regression.py"),
            ])

        self.codex.side_effect = generate
        self.assertIsNone(self.revise(fix_ci=True, dry_run=True))
        self.assert_no_publication()
        self.assertEqual(self.final_audit()["status"], "validated")

    def test_ci_recovery_can_retain_an_existing_browser_observation_probe(self):
        self.configure_failed_ci()
        assertion = "        self.assertEqual(self.display(), 8)"
        probe = '        self.context.add_init_script("window.initialScheme = document.documentElement.style.colorScheme")'
        self.feature_content = self.feature_content.replace(assertion, f"{probe}\n{assertion}")
        self.codex.side_effect = None
        self.codex.return_value = _proposal([self.repair(self.feature_content.replace("(), 8", "(), 4"))])
        self.assertIsNone(self.revise(fix_ci=True, dry_run=True))
        self.assertEqual(self.final_audit()["status"], "validated")

        changed = self.feature_content.replace("document.documentElement.style.colorScheme", "'dark'")
        self.codex.return_value = _proposal([self.repair(changed)])
        with self.assertRaisesRegex(CodingAgentError, "may not add or rewrite browser initialization scripts"):
            self.revise(fix_ci=True, dry_run=True)
        self.assert_no_publication()

    def test_ci_recovery_rejects_stale_untrusted_or_unfinished_runs(self):
        self.configure_failed_ci()
        for change, message in (
            ({"head_sha": _SHA}, "No trusted"),
            ({"workflow_id": 32}, "No trusted"),
            ({"path": ".github/workflows/untrusted.yml"}, "No trusted"),
            ({"event": "workflow_dispatch"}, "No trusted"),
            ({"status": "queued", "conclusion": None}, "has not completed"),
            ({"conclusion": "cancelled"}, "does not have a failed conclusion"),
            ({"conclusion": "success"}, "does not have a failed conclusion"),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(CodingAgentError, message):
                other = dict(self.ci_run, **change)
                self.github.list_workflow_runs.return_value = [other]
                self.github.get_workflow_run.return_value = other
                self.revise(fix_ci=True)
        self.github.download_step_log.assert_not_called()
        self.codex.assert_not_called()
        self.assert_no_publication()

    def test_ci_recovery_rejects_wrong_gate_or_tested_sha(self):
        self.configure_failed_ci()
        self.github.list_workflow_jobs.return_value = [dict(self.job, conclusion="success")]
        with self.assertRaisesRegex(CodingAgentError, "CI Gate did not complete with a failed conclusion"):
            self.revise(fix_ci=True)
        self.github.list_workflow_jobs.return_value = [self.job]
        self.set_failed_report(dict(self.ci_report, tested_sha=_SHA))
        with self.assertRaisesRegex(CodingAgentError, "commit identities do not match"):
            self.revise(fix_ci=True)
        self.github.download_step_log.assert_not_called()
        self.codex.assert_not_called()

    def test_ci_recovery_stops_for_infrastructure_and_protected_changes(self):
        self.configure_failed_ci()
        step = self.job["steps"][0]
        step["conclusion"] = "failure"
        with self.assertRaisesRegex(CodingAgentError, "Human infrastructure intervention"):
            self.revise(fix_ci=True)
        self.github.download_step_log.assert_not_called()
        step["conclusion"] = "success"
        self.codex.side_effect = None
        for path in (
            "tests/website/test_browser.py", "tests/run_ci_suite.py", ".github/workflows/ci.yml",
            "security/policy.md", "agents/coding_agent.py", "requirements-ci.txt",
        ):
            with self.subTest(path=path), self.assertRaisesRegex(CodingAgentError, "Human infrastructure intervention"):
                self.codex.return_value = _proposal([{"path": path, "content": "protected"}])
                self.revise(fix_ci=True)
        self.codex.return_value = _proposal([], blocked="human_infrastructure_required")
        with self.assertRaisesRegex(CodingAgentError, "Human infrastructure intervention"):
            self.revise(fix_ci=True)
        self.assert_no_publication()

    def test_ci_recovery_rejects_removing_disabling_or_replacing_assertions(self):
        self.configure_failed_ci()
        original_assertion = "self.assertEqual(self.display(), 8)"
        for change in (
            {"path": _FEATURE["path"], "delete": True},
            {
                "path": _FEATURE["path"],
                "content": self.feature_content.replace(
                    "self.display(), 8", "self.display(), 4"
                ),
            },
            self.repair(self.feature_content.replace(original_assertion, "pass")),
            self.repair(self.feature_content.replace("self.display()", "8")),
            self.repair(self.feature_content.replace("test_display", "test_replacement")),
            self.repair(self.feature_content + "\nclass Feature(unittest.TestCase):\n    pass\n"),
            self.repair(self.feature_content.replace("    def test", "    @unittest.skip('skip')\n    def test")),
            self.repair(self.feature_content.replace("    def test", "    @unittest.expectedFailure\n    def test")),
            self.repair("from unittest.mock import patch\n" + self.feature_content),
            self.repair(self.feature_content + "\ndef load_tests(*args):\n    return unittest.TestSuite()\n"),
            self.repair(self.feature_content.replace(original_assertion, "return\n        " + original_assertion)),
            self.repair(self.feature_content.replace(original_assertion, "self.page.set_content('<p>8</p>')\n"
                                                     "        " + original_assertion)),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(CodingAgentError, "Human infrastructure intervention"):
                self.codex.side_effect = None
                self.codex.return_value = _proposal([change])
                self.revise(fix_ci=True)
        self.assert_no_publication()

    def test_ci_recovery_protects_files_at_merge_base_and_base_tip(self):
        self.configure_failed_ci()
        self.codex.side_effect = None
        self.codex.return_value = _proposal([self.repair(self.feature_content.replace("(), 8", "(), 4"))])
        for commit in (_SHA, "e" * 40):
            with self.subTest(commit=commit):
                self.base_feature_entries = {commit: _FEATURE["path"] + "\0"}
                with self.assertRaisesRegex(CodingAgentError, "cannot change base feature files"):
                    self.revise(fix_ci=True)
                self.assertIn('"pr_introduced_feature_modules": []', self.codex.call_args.args[0])
        self.assert_no_publication()

    def test_ci_recovery_rechecks_branch_and_latest_run_before_push(self):
        self.configure_failed_ci()
        self.expected_paths = ["website/index.html"]
        self.codex.side_effect = None
        self.codex.return_value = _proposal([{"path": "website/index.html", "content": "revised"}])
        self.github.get_pull_request.side_effect = [self.pr, replace(self.pr, head_sha="d" * 40)]
        with self.assertRaisesRegex(CodingAgentError, "head changed while revising"):
            self.revise(fix_ci=True)
        self.github.get_pull_request.side_effect = None
        later = dict(self.ci_run, id=82, run_number=20, status="queued", conclusion=None)
        self.github.list_workflow_runs.side_effect = [[self.ci_run], [], [self.ci_run, later], []]
        self.github.get_workflow_run.side_effect = [self.ci_run, later]
        with self.assertRaisesRegex(CodingAgentError, "has not completed"):
            self.revise(fix_ci=True)
        self.assert_no_publication()
        self.assertEqual(self.final_audit()["status"], "failed")

    def test_fix_ci_requires_revision_target(self):
        with self.assertRaisesRegex(CodingAgentError, "--fix-ci requires --revise-pr"):
            process_issue(7, fix_ci=True, root=self.root, github=self.github, audit=self.audit)
        self.git.assert_not_called()
        self.codex.assert_not_called()


class IsolationRegressionTests(unittest.TestCase):
    def test_runner_keeps_node_entry_and_filters_the_coding_environment(self):
        with (
            patch.dict(os.environ, {
                "CODEX_HOME": "existing", "CODEX_API_KEY": "filtered", "OPENAI_API_KEY": "filtered",
                "CODEX_ACCESS_TOKEN": "filtered", "GITHUB_TOKEN": "filtered", "UNRELATED_SECRET": "filtered",
            }),
            patch("agents.utils.codex_runner._codex_command", return_value=["node", "codex.js"]),
            patch("agents.utils.codex_runner.subprocess.run") as launch,
        ):
            launch.return_value = subprocess.CompletedProcess([], 0, b'{"type":"turn.completed"}\n', b"")
            self.assertTrue(run_codex("prompt", sandbox="read-only").succeeded)
        args = launch.call_args.args[0]
        self.assertEqual(args[:2], ["node", "codex.js"])
        env = launch.call_args.kwargs["env"]
        self.assertEqual(env["CODEX_HOME"], "existing")
        for name in ("CODEX_API_KEY", "OPENAI_API_KEY", "CODEX_ACCESS_TOKEN", "GITHUB_TOKEN", "UNRELATED_SECRET"):
            self.assertNotIn(name, env)
        self.assertFalse(launch.call_args.kwargs["shell"])

    def test_git_authentication_is_scoped_to_push_and_destination(self):
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {
                "GITHUB_TOKEN": "synthetic-token", "CODEX_API_KEY": "synthetic-ai-key",
                "CODEX_ACCESS_TOKEN": "synthetic-personal-token", "GIT_TRACE_CURL": "1",
            }),
            patch("agents.utils.git_transport.subprocess.run") as launch,
        ):
            root = Path(directory)
            launch.return_value = subprocess.CompletedProcess([], 0, b"", b"")
            _git(root, root, "status")
            _git(root, root, "push", "--no-follow-tags", _PUSH_URL, f"HEAD:refs/heads/{_BRANCH}")

        status, push = launch.call_args_list
        self.assertNotIn("GIT_CONFIG_COUNT", status.kwargs["env"])
        for call in (status, push):
            self.assertNotIn("GITHUB_TOKEN", call.kwargs["env"])
            self.assertNotIn("CODEX_API_KEY", call.kwargs["env"])
            self.assertNotIn("CODEX_ACCESS_TOKEN", call.kwargs["env"])
            self.assertNotIn("GIT_TRACE_CURL", call.kwargs["env"])
            self.assertNotIn("synthetic-token", " ".join(call.args[0]))
            self.assertFalse(call.kwargs["shell"])

        env = push.kwargs["env"]
        config = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
                  for i in range(int(env["GIT_CONFIG_COUNT"]))}
        scheme, encoded = config[f"http.{_PUSH_URL}.extraHeader"].split()[-2:]
        self.assertEqual(scheme, "Basic")
        self.assertEqual(base64.b64decode(encoded), b"x-access-token:synthetic-token")
        self.assertEqual(config[f"http.{_PUSH_URL}.followRedirects"], "false")
        self.assertEqual(config[f"http.{_PUSH_URL}.sslVerify"], "true")
        self.assertEqual(config["credential.helper"], "")

    def test_fetch_scopes_auth_and_filters_review_credentials(self):
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"GITHUB_TOKEN": "synthetic-token", "GITHUB_APP_PRIVATE_KEY_PATH": "mock-pem-path"}),
            patch("agents.utils.git_transport.subprocess.run") as launch,
        ):
            root = Path(directory)
            launch.return_value = subprocess.CompletedProcess([], 0, b"", b"")
            _git(root, root, "fetch", "--no-tags", _PUSH_URL, f"refs/heads/{_BRANCH}")
        env = launch.call_args.kwargs["env"]
        self.assertNotIn("GITHUB_APP_PRIVATE_KEY_PATH", env)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("synthetic-token", " ".join(launch.call_args.args[0]))
        config = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
                  for i in range(int(env["GIT_CONFIG_COUNT"]))}
        self.assertTrue(config[f"http.{_PUSH_URL}.extraHeader"].startswith("Authorization: Basic "))
        self.assertEqual(config[f"http.{_PUSH_URL}.followRedirects"], "false")

    def test_audit_rejects_unsanitized_stage_data(self):
        with TemporaryDirectory() as directory:
            logger = AuditLogger(Path(directory))
            with self.assertRaises(ValueError):
                logger.record_coding_step(7, CodingStep.CODEX, "secret", dry_run=True)
            with self.assertRaises(ValueError):
                logger.record_coding_step(7, "secret", "failed", dry_run=True)
            with self.assertRaises(ValueError):
                logger.record_coding_step(7, CodingStep.FEEDBACK, "failed", dry_run=True, revision={"body": "raw"})
            self.assertFalse(logger.path.exists())
