"""Run bounded-time Git commands with scoped HTTPS authentication."""

import base64
import os
import re
import subprocess
from pathlib import Path


_GIT_EXCLUDED_ENV = {
    "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_ENTERPRISE_TOKEN",
    "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "SSH_ASKPASS",
    "GITHUB_APP_PRIVATE_KEY_PATH",
}


class GitTransportError(RuntimeError):
    """Sanitized Git invocation failure."""


def run_git(root: Path, hooks: Path, *args: str) -> str:
    try:
        env = {
            key: value for key, value in os.environ.items()
            if not key.upper().startswith("GIT_") and key.upper() not in _GIT_EXCLUDED_ENV
        }
        env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never")
        if args[0] in {"fetch", "push"}:
            # Keep credentials scoped to this HTTPS destination and off argv and disk.
            url = args[-2]
            token = os.environ.get("GITHUB_TOKEN", "").strip()
            if (token or args[0] == "push") and not re.fullmatch(r"[A-Za-z0-9_-]+", token):
                raise GitTransportError("A valid GITHUB_TOKEN is required for authenticated Git operations")
            config = (
                ("credential.helper", ""),
                ("core.askPass", ""),
                ("http.extraHeader", ""),
                (f"http.{url}.extraHeader", ""),
                (f"http.{url}.followRedirects", "false"),
                (f"http.{url}.sslVerify", "true"),
                ("protocol.allow", "never"),
                ("protocol.https.allow", "always"),
            )
            if token:
                auth = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
                config += ((f"http.{url}.extraHeader", f"Authorization: Basic {auth}"),)
            env["GIT_CONFIG_COUNT"] = str(len(config))
            for index, (key, value) in enumerate(config):
                env[f"GIT_CONFIG_KEY_{index}"] = key
                env[f"GIT_CONFIG_VALUE_{index}"] = value
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", f"core.hooksPath={hooks}", "-c", "core.fsmonitor=false",
             "-c", "commit.gpgSign=false", *args],
            cwd=root, env=env, capture_output=True, check=True, shell=False, timeout=120,
        )
        return result.stdout.decode("utf-8")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    raise GitTransportError("Git operation failed")
