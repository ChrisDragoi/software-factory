"""Test the issue workflow with mocked Git, GitHub and Codex."""

import base64
import json
import os
import stat
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import UUID

from agents.coding_agent import CodingAgentError, _git, _validate_name, process_issue
from agents.utils.audit_logger import AuditLogger, CodingStep
from agents.utils.codex_runner import CodexResult, ExecutionError, run_codex
from agents.utils.github_client import GitHubError, Issue, PullRequest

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
def _proposal(changes):
    return CodexResult(0, 0.1, (
        {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps({"changes": changes})}},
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
        self.pull = PullRequest(12, "Title", None, "open", _BRANCH, "main", _SHA)
        self.attempt = self.enterContext(patch("agents.coding_agent.uuid4", return_value=_ATTEMPT))
        self.github.create_pull_request.return_value = self.pull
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

    def test_success_and_pull_request(self):
        self.assertEqual(self.run_issue(), self.pull)
        self.github.get_issue.assert_called_once_with(7)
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
            patch("agents.coding_agent.subprocess.run") as launch,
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

    def test_audit_rejects_unsanitized_stage_data(self):
        with TemporaryDirectory() as directory:
            logger = AuditLogger(Path(directory))
            with self.assertRaises(ValueError):
                logger.record_coding_step(7, CodingStep.CODEX, "secret", dry_run=True)
            with self.assertRaises(ValueError):
                logger.record_coding_step(7, "secret", "failed", dry_run=True)
            self.assertFalse(logger.path.exists())
