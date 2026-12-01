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

## GitHub App for review publication

Install the dedicated GitHub App on the target repository and grant it
**Pull requests: Read and write**. The Review Agent signs a short-lived JWT
using the App's RSA PEM private key and requests an installation token for
the configured repository with pull-request write access. It keeps the token
in memory and refreshes it within one minute of expiry. Review publication
requires the App. The existing `GITHUB_TOKEN` path remains available to the
Coding Agent and for authenticated review reads.

Keep the PEM outside the repository and restrict access to your local
account. Use the App ID from the app settings and the installation ID from
the app's installation settings. Keep the system clock synchronized for JWT
validation. Configure and test from the repository root in PowerShell.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements.txt
$env:GITHUB_REPOSITORY = 'ChrisDragoi/software-factory'
$env:GITHUB_APP_ID = Read-Host 'GitHub App ID'
$env:GITHUB_APP_INSTALLATION_ID = Read-Host 'GitHub App installation ID'
$env:GITHUB_APP_PRIVATE_KEY_PATH = Read-Host 'Absolute path to the GitHub App PEM'
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -B -m agents.review_agent 2 1 --dry-run
```

The unit tests use a generated test key and mock GitHub. Dry-run reads the
issue and PR, runs Codex, and records the result locally. It skips App token
exchange and review publication. Private repository reads still need a
suitable read token in `GITHUB_TOKEN`. An installation or permission mismatch
on publication is reported through the existing publish audit stage.
