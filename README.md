# software-factory
Agentic software factory for automated static website maintenance

## Local Codex authentication

Both agents use the local Codex CLI's existing ChatGPT subscription login.
Run `codex login` interactively if the CLI has no ChatGPT session. The runner
forces ChatGPT login and lets Codex locate its persisted login via the OS
credential store or the normal Codex home. Python never reads or copies the
credentials. The runner passes only allowlisted platform and credential-store
location variables. GitHub credentials stay with the trusted Python
orchestrator and Git subprocesses.

Each request starts a fresh, ephemeral conversation in a temporary read-only
workspace. The runner skips personal CLI configuration and disables shell
tools, plugins, hooks, and web and browser tools. It starts with an empty MCP
configuration. The Coding Agent receives website files and issue data through
its prompt and proposes UTF-8 file replacements or deletions as JSON. Python
validates and applies those changes. The independent Review Agent consumes
GitHub patches and returns a structured review.

This setup trusts the local Codex executable, operating system, and any
enforced system policy. A compromised CLI or host is outside these protections.
Issue text, website source and patches are sent to the Codex service, so keep
secrets out of those inputs. Coding proposals have a bounded context and
cannot create binary files. The orchestrators do not execute generated code.

Run the shared authenticated smoke test with
`python -B tests/integration_codex.py`. It submits a synthetic prompt and
verifies the sanitized local audit record without contacting GitHub.
