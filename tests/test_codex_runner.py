"""Test the Codex runner without starting the CLI."""

import subprocess
import unittest
from unittest.mock import Mock, patch

from agents.utils.codex_runner import ExecutionError, run_codex


class CodexRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.run_process: Mock = self.enterContext(
            patch("agents.utils.codex_runner.subprocess.run")
        )
        self.enterContext(
            patch("agents.utils.codex_runner._codex_command", return_value=["codex"])
        )

    def complete(self, stdout: bytes, stderr: bytes = b"", code: int = 0) -> None:
        self.run_process.return_value = subprocess.CompletedProcess(
            ["codex"], code, stdout, stderr
        )

    def test_success_uses_utf8_stdin_and_safe_defaults(self) -> None:
        output = '{"type":"turn.completed","message":"café"}\r\n'
        self.complete(output.encode("utf-8"), "café".encode("utf-8"))
        result = run_codex("--dangerously-bypass-approvals-and-sandbox café")
        self.run_process.assert_called_once()
        command = self.run_process.call_args.args[0]
        options = self.run_process.call_args.kwargs
        self.assertEqual(command[-8:], ["exec", "--sandbox", "read-only", "--json",
                                        "--ignore-user-config", "--skip-git-repo-check", "--ephemeral", "-"])
        self.assertEqual(options["input"], "--dangerously-bypass-approvals-and-sandbox caf\u00e9".encode("utf-8"))
        self.assertTrue(options["capture_output"])
        self.assertIsNone(options["cwd"])
        self.assertEqual(options["timeout"], 120)
        self.assertFalse(options["check"])
        self.assertFalse(options["shell"])
        self.assertTrue(result.succeeded)
        self.assertEqual(result.exit_code, 0)
        self.assertGreaterEqual(result.duration_seconds, 0)
        self.assertEqual(result.events[0]["message"], "café")
        self.assertEqual(result.stdout, output)
        self.assertEqual(result.stderr, "café")

    def test_nonzero_exit_and_failure_event(self) -> None:
        self.complete(b'{"type":"turn.failed"}\n', b"permission denied", code=7)
        result = run_codex("prompt", sandbox="workspace-write", cwd="workspace")
        self.assertFalse(result.succeeded)
        self.assertEqual(result.exit_code, 7)
        self.assertEqual(result.errors, (ExecutionError.NONZERO_EXIT, ExecutionError.CODEX_FAILURE))
        self.assertIn("workspace-write", self.run_process.call_args.args[0])
        self.assertEqual(self.run_process.call_args.kwargs["cwd"], "workspace")

    def test_failure_event_with_zero_exit(self) -> None:
        self.complete(b'{"type":"error"}\n')
        self.assertEqual(run_codex("prompt").errors, (ExecutionError.CODEX_FAILURE,))

    def test_timeout_preserves_partial_output_when_available(self) -> None:
        self.run_process.side_effect = subprocess.TimeoutExpired(
            "codex", 2, output=b'{"type":"thread.started"}\n', stderr=b"partial"
        )
        result = run_codex("prompt", timeout_seconds=2)
        self.assertIsNone(result.exit_code)
        self.assertEqual(result.stderr, "partial")
        self.assertEqual(result.events, ({"type": "thread.started"},))
        self.assertEqual(result.errors, (ExecutionError.TIMEOUT,))
        self.assertEqual(self.run_process.call_args.kwargs["timeout"], 2)

    def test_malformed_output_keeps_valid_events(self) -> None:
        self.complete(b'junk\n[]\n{}\n{"type":"bad","n":NaN}\n{"type":"ok"}\n')
        result = run_codex("prompt")
        self.assertFalse(result.succeeded)
        self.assertEqual(result.events, ({"type": "ok"},))
        self.assertEqual(result.errors, (ExecutionError.MALFORMED_JSONL,))

    def test_invalid_utf8_and_empty_event_stream(self) -> None:
        self.complete(b"", b"\xff")
        result = run_codex("prompt")
        self.assertEqual(result.errors, (ExecutionError.INVALID_UTF8, ExecutionError.MISSING_EVENTS))

    def test_launch_error_is_sanitized(self) -> None:
        self.run_process.side_effect = FileNotFoundError("sensitive path")
        result = run_codex("prompt")
        self.assertEqual(result.errors, (ExecutionError.START_FAILED,))
        self.assertNotIn("sensitive path", repr(result))

    def test_rejects_invalid_configuration_before_launch(self) -> None:
        with self.assertRaises(ValueError):
            run_codex("prompt", sandbox="danger-full-access")
        for timeout in (0, -1, float("inf"), float("nan")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                run_codex("prompt", timeout_seconds=timeout)
        self.run_process.assert_not_called()
