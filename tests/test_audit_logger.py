"""Test local JSONL audit records using synthetic execution results."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from agents.utils.audit_logger import AgentIdentity, AuditAction, AuditLogger
from agents.utils.codex_runner import CodexResult, ExecutionError


class AuditLoggerTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.logger = AuditLogger(Path(temporary) / "audit" / "local")

    def record(self, result: CodexResult) -> str:
        return self.logger.record_execution(
            agent=AgentIdentity.CODING,
            issue_number=42,
            action=AuditAction.IMPLEMENT_ISSUE,
            result=result,
        )

    def test_default_location(self) -> None:
        self.assertEqual(
            AuditLogger().path,
            Path(__file__).resolve().parents[1] / "audit" / "local" / "executions.jsonl",
        )

    def test_appends_audits_with_unique_ids_and_codex_metadata(self) -> None:
        thread_id = "550e8400-e29b-41d4-a716-446655440000"
        events = (
            {"type": "thread.started", "thread_id": thread_id},
            {"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 3}},
        )
        result = CodexResult(0, 0.1, events, "", "", ())
        first_id, second_id = self.record(result), self.record(result)
        first, second = map(json.loads, self.logger.path.read_text(encoding="utf-8").splitlines())
        self.assertNotEqual(UUID(first_id), UUID(second_id))
        self.assertEqual(first["execution_id"], first_id)
        self.assertEqual(second["execution_id"], second_id)
        self.assertEqual(datetime.fromisoformat(first["timestamp"]).utcoffset(), timedelta(0))
        self.assertEqual(first["agent"], "coding")
        self.assertEqual(first["issue_number"], 42)
        self.assertEqual(first["action"], "implement_issue")
        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(first["codex_thread_id"], thread_id)
        self.assertEqual(first["token_usage"], {"input_tokens": 12, "output_tokens": 3})

    def test_security_classification_never_copies_raw_data(self) -> None:
        events = (
            {"type": "thread.started", "thread_id": "fake-token"},
            {"type": "turn.completed", "usage": {
                "input_tokens": "fake-token", "output_tokens": True, "cached_input_tokens": -1,
                "private-field": 123,
            }},
            {"type": "error", "message": "raw error text"},
        )
        result = CodexResult(
            1, 0.1, events, "raw prompt text",
            "Sandbox denied: fake-token\nApproval required\nPermission denied\n"
            "Authentication failed: API_KEY=fake-token",
            (ExecutionError.NONZERO_EXIT, ExecutionError.CODEX_FAILURE),
        )
        self.record(result)
        raw_log = self.logger.path.read_text(encoding="utf-8")
        for secret in ("fake-token", "API_KEY", "raw prompt text", "raw error text", "private-field"):
            self.assertNotIn(secret, raw_log)
        event = json.loads(raw_log)
        self.assertEqual(event["status"], "failed")
        self.assertEqual(event["errors"], ["nonzero_exit", "codex_failure"])
        self.assertEqual(event["security_failures"], [
            "sandbox_denied", "approval_denied", "permission_denied", "authentication_failed",
        ])
        self.assertNotIn("codex_thread_id", event)
        self.assertNotIn("token_usage", event)

    def test_timeout_status_and_invalid_metadata(self) -> None:
        result = CodexResult(None, 2, (), "", "", (ExecutionError.TIMEOUT,))
        with self.assertRaises(ValueError):
            self.logger.record_execution(
                agent=AgentIdentity.CODING, issue_number=True,
                action=AuditAction.IMPLEMENT_ISSUE, result=result,
            )
        self.assertFalse(self.logger.path.exists())
        self.record(result)
        data = json.loads(self.logger.path.read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "timed_out")
        self.assertEqual(data["errors"], ["timeout"])
