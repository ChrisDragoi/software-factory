"""Run Codex non-interactively and parse its JSONL event stream."""

import json
import math
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from time import monotonic
from typing import Literal

SandboxMode = Literal["read-only", "workspace-write"]


_LOCAL_ENV = (
    "PATH", "HOME", "USERPROFILE", "CODEX_HOME", "SystemRoot", "WINDIR",
    "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG", "LC_ALL",
    "TEMP", "TMP", "TMPDIR",
)
_DISABLED_FEATURES = (
    "shell_tool", "shell_snapshot", "hooks", "apps", "plugins", "remote_plugin",
    "browser_use", "in_app_browser", "computer_use", "view_image",
    "image_generation", "skill_mcp_dependency_install", "code_mode_host", "multi_agent_v2",
)


def _local_codex_env() -> dict[str, str]:
    """Keep login-store locations and platform plumbing, excluding credential variables."""
    return {name: os.environ[name] for name in _LOCAL_ENV if name in os.environ}


class ExecutionError(str, Enum):
    """Stable error codes that are safe to include in audit records."""

    START_FAILED = "start_failed"
    NONZERO_EXIT = "nonzero_exit"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    INVALID_UTF8 = "invalid_utf8"
    MALFORMED_JSONL = "malformed_jsonl"
    MISSING_EVENTS = "missing_events"
    CODEX_FAILURE = "codex_failure"


@dataclass(frozen=True)
class CodexResult:
    """Execution metadata and captured output for in-memory consumers."""

    exit_code: int | None
    duration_seconds: float
    events: tuple[dict[str, object], ...] = field(repr=False)
    stdout: str = field(repr=False)
    stderr: str = field(repr=False)
    errors: tuple[ExecutionError, ...]

    @property
    def succeeded(self) -> bool:
        """Return whether the CLI exited successfully and its output parsed."""
        return self.exit_code == 0 and not self.errors


def _codex_command() -> list[str]:
    if os.name != "nt":
        return ["codex"]

    if executable := shutil.which("codex.exe"):
        return [executable]

    # Windows npm installs expose a batch shim. Run its JS entry point
    # through Node directly to avoid launching a command shell.
    if shim := shutil.which("codex.cmd"):
        directory = Path(shim).parent
        entry = directory / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        local_node = directory / "node.exe"
        node = str(local_node) if local_node.is_file() else shutil.which("node.exe")
        if node and entry.is_file():
            return [node, str(entry)]
    raise FileNotFoundError("Codex executable or supported npm installation unavailable")


def _decode(output: bytes | None, errors: list[ExecutionError]) -> str:
    if output is None:
        return ""
    try:
        return output.decode("utf-8")
    except UnicodeDecodeError:
        if ExecutionError.INVALID_UTF8 not in errors:
            errors.append(ExecutionError.INVALID_UTF8)
        return output.decode("utf-8", errors="replace")


def _reject_json_constant(value: str) -> None:
    raise ValueError("Nonstandard JSON constant")


def _unique_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys")
    return result


def parse_final_json(result: CodexResult, *, max_length: int) -> object:
    """Parse only the final agent message from a completed turn."""
    final = None
    completed = False
    for event in result.events:
        item = event.get("item")
        if event.get("type") == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
            final = item.get("text")
            completed = False
        elif event.get("type") == "turn.completed":
            completed = True
    if not result.succeeded or not completed or not isinstance(final, str) or len(final) > max_length:
        raise ValueError("Missing or oversized final response")
    return json.loads(final, object_pairs_hook=_unique_json_keys, parse_constant=_reject_json_constant)


def _parse_events(stdout: str, errors: list[ExecutionError]) -> tuple[dict[str, object], ...]:
    events: list[dict[str, object]] = []
    for line in stdout.split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            event = None
        if isinstance(event, dict) and isinstance(event.get("type"), str) and event["type"]:
            events.append(event)
        elif ExecutionError.MALFORMED_JSONL not in errors:
            errors.append(ExecutionError.MALFORMED_JSONL)
    return tuple(events)


def run_codex(
    prompt: str,
    *,
    cwd: Path | str | None = None,
    sandbox: SandboxMode = "read-only",
    timeout_seconds: float = 300,
) -> CodexResult:
    """Send a prompt over UTF-8 stdin and return captured output and diagnostics."""
    if sandbox not in ("read-only", "workspace-write"):
        raise ValueError("Unsupported Codex sandbox mode")
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive and finite")

    prompt_bytes = prompt.encode("utf-8")
    start = monotonic()
    errors: list[ExecutionError] = []
    exit_code = None
    raw_stdout = raw_stderr = None

    try:
        command = [
            *_codex_command(),
            "-c", 'forced_login_method="chatgpt"',
            "-c", 'cli_auth_credentials_store="auto"',
            "-c", 'model_provider="openai"',
            "-c", 'shell_environment_policy.inherit="none"',
            "-c", 'web_search="disabled"',
            "-c", "mcp_servers={}",
            "-c", "skills.bundled.enabled=false",
            "-c", "skills.include_instructions=false",
            "-c", "project_doc_max_bytes=0",
            "-c", "sandbox_workspace_write.network_access=false",
            "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
            *[argument for feature in _DISABLED_FEATURES for argument in ("--disable", feature)],
            "--ask-for-approval", "never",
            "exec", "--sandbox", sandbox, "--json",
            "--ignore-user-config", "--skip-git-repo-check", "--ephemeral", "-",
        ]
        completed = subprocess.run(
            command,
            input=prompt_bytes,
            capture_output=True,
            cwd=cwd,
            timeout=timeout_seconds,
            check=False,
            shell=False,
            env=_local_codex_env(),
        )
        exit_code = completed.returncode
        raw_stdout, raw_stderr = completed.stdout, completed.stderr
        if exit_code != 0:
            errors.append(ExecutionError.NONZERO_EXIT)
    except subprocess.TimeoutExpired as exc:
        errors.append(ExecutionError.TIMEOUT)
        raw_stdout, raw_stderr = exc.stdout, exc.stderr
    except OSError:
        errors.append(ExecutionError.START_FAILED)

    duration = monotonic() - start
    stdout = _decode(raw_stdout, errors)
    stderr = _decode(raw_stderr, errors)
    events = _parse_events(stdout, errors)
    if any(event["type"] in ("error", "turn.failed") for event in events):
        errors.append(ExecutionError.CODEX_FAILURE)
    if exit_code == 0 and not events:
        errors.append(ExecutionError.MISSING_EVENTS)
    return CodexResult(exit_code, duration, events, stdout, stderr, tuple(errors))
