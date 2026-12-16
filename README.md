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
its prompt and proposes UTF-8 product and feature-test file replacements or deletions as JSON. Python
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

## GitHub permissions and verified CI review

Use a repository-scoped fine-grained token in `GITHUB_TOKEN` for review
reads. Grant **Actions: Read** to retrieve workflow runs, attempt jobs and
artifacts. For private repositories also grant **Pull requests: Read** and
**Issues: Read** for the PR, its diff and the assigned issue. Keep the
dedicated GitHub App on **Pull requests: Read and write** for review
publication. Its permissions and repository-scoped installation token stay
the same. The App credential and read token stay with the Python
orchestrator. [GitHub artifact API](https://docs.github.com/en/rest/actions/artifacts#download-an-artifact)

Run from the repository root in PowerShell with CPython 3.13 and an existing
Codex CLI subscription login. Use the actual PR and issue numbers when prompted.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: --no-deps -r requirements.txt
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
$env:GITHUB_REPOSITORY = 'ChrisDragoi/software-factory'
$readToken = Read-Host 'GitHub token with Actions read access' -AsSecureString
$env:GITHUB_TOKEN = [System.Net.NetworkCredential]::new('', $readToken).Password
$prNumber = [int](Read-Host 'Pull request number')
$issueNumber = [int](Read-Host 'Assigned issue number')
.\.venv\Scripts\python.exe -B -m agents.review_agent $prNumber $issueNumber --dry-run
```

To publish the independent review, configure the GitHub App installation
and run the reviewer without `--dry-run`. Keep the RSA PEM outside the
repository and restrict access to your account.

```powershell
$env:GITHUB_APP_ID = Read-Host 'GitHub App ID'
$env:GITHUB_APP_INSTALLATION_ID = Read-Host 'GitHub App installation ID'
$env:GITHUB_APP_PRIVATE_KEY_PATH = Read-Host 'Absolute path to the GitHub App PEM'
.\.venv\Scripts\python.exe -B -m agents.review_agent $prNumber $issueNumber
```

The reviewer requires the latest applicable `pull_request` run of
`.github/workflows/ci.yml` for the open PR targeting `main`. Its latest
attempt must complete successfully, including **CI Gate**, and publish a
valid, unexpired `ci-test-report-{PR_HEAD_SHA}` artifact. The report must
match both the current PR head and GitHub's current synthetic merge SHA.
It must show the infrastructure, static and browser suites passing, clean
secret scans, and passing feature tests for website changes.

A running CI attempt produces a retryable blocker. Missing PR associations
(sometimes returned for forks), expired evidence, and inconsistent or failed
runs block review. If the base branch moves, the reviewer requires fresh
evidence for the current merge SHA. If a rerun does not publish an artifact
for its current attempt, start a fresh PR-triggered run. Manual dispatch
evidence does not apply to a PR review.

### Review provenance

The reviewer fetches GitHub's tested PR merge into a temporary bare repository
and verifies the exact head, base and first-parent history. It reads the full
PR patch from Git and checks its paths against GitHub's file listing. The review
context includes the initial commit, upstream merges, and later revisions.
Each CI recovery includes its exact parent-to-child patch. The reviewer
applies product, acceptance and regression criteria to the complete patch,
and the orchestrator revalidates the recovery rules on each recovery commit.

The execution host's `audit/local/executions.jsonl` supplies revision mode.
Git commit messages and PR descriptions are untrusted. Each first-parent
revision after the initial commit needs a coherent published record, including
the verified recovery stage and failed run reference for CI repairs. A failed
or dry-run attempt cannot classify a commit. If a separate host runs review,
transfer the complete, repository-specific audit from the trusted execution
host and use `--provenance-audit <path>`. The local JSONL is unsigned and
requires OS-level write protection and trusted custody. For unattended
multi-host use, retain these records in storage controlled by the trusted
orchestrator. Use **Contents: Read** for the Git fetch on private repositories.

A provenance blocker is recorded separately from CI and review findings.
Missing or contradictory published records, unavailable Git objects,
unrecognized merges, and bounded review inputs stop the review. The workflow
expects first-parent history to be retained. For old recovery records without
a base tip, review protects paths found in the tested base's history. A newer
same-named upstream test can therefore block verification of a legacy repair.
Historical run identifiers come from the trusted coding audit, which records
the failed CI evidence verification at recovery time.

Both modes verify CI before invoking Codex and recheck it after the review.
Dry-run writes a local audit record without exchanging an App token or
publishing. The reviewer sends Codex only a validated CI summary and
evaluates the patch independently. Audit entries record CI verification
status, run ID and attempt, and verified commit identifiers.


### Revise a PR after the independent reviewer requests changes

Use a clean local `main` checkout. In PowerShell, set the immutable GitHub
user ID of the trusted Review App's bot account. Use the slug of the App
that you installed for review publication.

```powershell
$appSlug = Read-Host 'Trusted Review App slug'
$botLogin = [Uri]::EscapeDataString("${appSlug}[bot]")
$bot = Invoke-RestMethod -UseBasicParsing "https://api.github.com/users/$botLogin"
if ($bot.type -ne 'Bot' -or $bot.id -le 0) { throw 'Expected the trusted Review App bot' }
$env:GITHUB_REVIEW_BOT_ID = [string]$bot.id
$codingToken = Read-Host 'Coding Agent GitHub token' -AsSecureString
$env:GITHUB_TOKEN = [System.Net.NetworkCredential]::new('', $codingToken).Password
$issueNumber = [int](Read-Host 'Original issue number')
$prNumber = [int](Read-Host 'Existing pull request number')

# Optional validation run
.\.venv\Scripts\python.exe -B -m agents.coding_agent $issueNumber --revise-pr $prNumber --dry-run

# Push the correction to the same PR
.\.venv\Scripts\python.exe -B -m agents.coding_agent $issueNumber --revise-pr $prNumber
```

Set `$issueNumber` and `$prNumber` to the original issue and existing PR
numbers. Revision uses the Coding Agent's existing `GITHUB_TOKEN` to read
the issue, PR and review history and, for publication, to fetch and update
the branch. Use a token scoped to the repository with **Issues: Read**,
**Pull requests: Read** and **Contents: Read and write** for the revision.
Git uses the local checkout's configured `user.name` and `user.email`
for the revision commit.

1. After CI passes, run the independent Review Agent. If it publishes
   **Changes requested**, leave the issue and PR open.
2. Run revision mode for that issue and PR. It checks the original
   agent-generated branch and `Closes #<issue>` link, and takes feedback
   from the trusted bot's latest decisive review for the current PR head.
   If a newer review superseded the feedback or the PR head changed,
   obtain a fresh review after CI passes.
3. Review the revision result. A successful push adds a fast-forward
   commit to the same branch and triggers CI on the PR. Dry-run fetches
   into a temporary detached checkout, validates the proposal, and
   records the attempt locally.
4. After the new **CI Gate** passes, restore the review read token with
   **Actions: Read** and run the independent reviewer again for the same
   issue and PR. Continue with the protected merge once the correction
   is approved.

The local audit log records `revise_pull_request` stages with the revision
attempt ID, issue and PR numbers, review ID, previous SHA, and resulting
commit SHA when a commit was created. A failed push can therefore have a
resulting SHA for a commit that existed only in the temporary checkout.


### Recover a PR after CI fails

If the latest CI Gate for the current PR head failed, use the same issue
and PR with CI recovery enabled. Start from a clean local `main` and use
the revision setup above. Add **Actions: Read** to the Coding Agent token
so it can read the CI evidence and failed test step logs.

```powershell
.\.venv\Scripts\python.exe -B -m agents.coding_agent 8 --revise-pr 9 --fix-ci --dry-run
.\.venv\Scripts\python.exe -B -m agents.coding_agent 8 --revise-pr 9 --fix-ci
```

The agent verifies the current PR head, synthetic merge SHA, failed run
attempt and its evidence. It reads only failed website test steps and gives
Codex bounded, redacted diagnostic lines. Earlier actionable feedback from
the configured Review App is context when its commit is an ancestor of the
current head. A current changes-requested review is unnecessary in this
mode.

Recovery can fix the product or repair selectors, fixtures, setup, interactions,
timing and assertions in feature modules introduced by the PR. The orchestrator
fetches the target branch and protects feature paths present at the merge base
or the current base tip. It also checks that a repair keeps existing test
identities and permits additional discoverable regression tests.
Start each changed test module with
`# CI repair: criterion: <original issue criterion>; rationale: <reason for the change>`.
The independent reviewer checks that rationale against the issue and the diff,
including whether the tests exercise the real site and would fail if the
acceptance behavior regressed. The orchestrator screens common bypasses and the
isolated CI run executes the proposed tests. Protected changes and failures
outside the website test steps require human intervention.

A successful recovery adds one guarded fast-forward commit to the same PR.
Wait for the new CI Gate and run the independent reviewer manually after
it passes. The revision audit records the run ID and attempt with the
original and resulting commit SHAs.

[GitHub Actions step logs API](https://docs.github.com/en/rest/actions/workflow-jobs#download-step-logs-for-a-workflow-run-job).

## Milestone 1 CI

From the repository root in PowerShell with CPython 3.13:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: --no-deps -r requirements-ci.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe -B tests/run_ci_suite.py infrastructure
.\.venv\Scripts\python.exe -B tests/run_ci_suite.py static
.\.venv\Scripts\python.exe -B tests/run_ci_suite.py browser
```

All three suites are mandatory. The infrastructure suite discovers
`tests/test_*.py`. The authenticated `tests/integration_codex.py` smoke
test is run separately. Static tests parse HTML and CSS and resolve local
references. Chromium serves the website on a temporary loopback port and
checks the homepage on desktop and mobile.

The workflow runs on pull requests targeting `main` and on manual
dispatch. PR runs test GitHub's synthetic merge commit. Manual runs test
the selected ref. The hosted runner uses a read-only contents token,
disables checkout credential persistence, and passes no repository
secrets to the tests. After the first GitHub run, select **CI Gate** as a
required status check in the branch protection rule or ruleset for
`main`. See [GitHub's protected branch documentation](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches#require-status-checks-before-merging).

Each run attempts to publish `ci-test-report.json` in the
`ci-test-report-<sha>` artifact for 14 days. The artifact name uses the
PR head SHA on PR runs and the selected commit SHA on manual runs.
The versioned JSON contains the event, run ID and attempt, PR head SHA
(null for manual dispatch), actual checked-out commit SHA (null if
checkout could not be verified), and the three suite outcomes. Use the
GitHub job conclusion along with the report when evaluating a run.


### Ticket-specific feature tests

The Coding Agent proposes product changes under `website/` and feature-test
changes under `tests/website/features/`. Website changes require a new or
updated feature test module. The independent Review Agent checks the
patches against each ticket's acceptance criteria and requests changes for
missing, trivial, or misleading coverage.

Feature tests are discovered by unittest in `tests/website/features/`. Use
`test_*.py` modules and add `__init__.py` to nested test packages. Keep tests
focused on observable acceptance criteria. For browser tests, serve the real
`website/` from a loopback HTTP server and use the pinned Playwright Chromium.
Unit tests can also check the source directly when that verifies the criterion.

Run feature tests you trust locally after following the CI setup above.

```powershell
.\.venv\Scripts\python.exe -B tests/run_ci_suite.py features
```

CI runs generated Python in a digest-pinned Playwright container without
external networking, credentials, or writable repository mounts. The container
can use loopback and temporary storage. It receives the website, feature files,
the test runner and preinstalled Python toolchain as read-only inputs. General
checks and evidence publication run on the host. The evidence includes
`feature_tests` with the CI step outcome and a result. An absent or empty
directory records `empty`. Failures, skips, runner errors and skipped CI
execution block **CI Gate**. Test code is responsible for making meaningful
assertions, so passing CI still requires independent acceptance-criteria review.

### Secret scanning

CI downloads Gitleaks 8.30.1 from its [official release](https://github.com/gitleaks/gitleaks/releases/tag/v8.30.1)
and verifies the Linux archive against a pinned SHA-256. It scans the checked-out
files and all history reachable from the tested commit, including merge diffs.
Gitleaks uses its built-in rules and disregards inline allow comments. CI logs
and the JSON evidence contain only outcomes. Both scans must report `clean`
for **CI Gate** to pass. The `secret_scan` field records the step outcome and
the `worktree` and `history` results (`clean`, `detected`, `error`, or
`skipped`). If setup fails before either scan, the step records failure and the
unrun scans are marked skipped.

Run the following from the repository root in PowerShell on Windows x64.
The file scan includes tracked and non-ignored untracked working files. The
history scan follows `HEAD`.

```powershell
$version = '8.30.1'
$asset = "gitleaks_${version}_windows_x64.zip"
$scanDir = Join-Path ([System.IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $scanDir | Out-Null
$archive = Join-Path $scanDir $asset
Invoke-WebRequest -UseBasicParsing "https://github.com/gitleaks/gitleaks/releases/download/v$version/$asset" -OutFile $archive
if ((Get-FileHash $archive -Algorithm SHA256).Hash -ne 'd29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e') {
    throw 'Gitleaks archive checksum mismatch'
}
Expand-Archive $archive -DestinationPath $scanDir
$gitleaks = Join-Path $scanDir 'gitleaks.exe'
& $gitleaks version
if ((git rev-parse --is-shallow-repository) -ne 'false') { throw 'Fetch full Git history before scanning' }
if (Test-Path -LiteralPath '.gitleaksignore') { throw 'Repository .gitleaksignore is unsupported by CI' }
$config = Join-Path $scanDir 'default.toml'
Set-Content -LiteralPath $config -Encoding ascii -Value '[extend]', 'useDefault = true'
$tree = Join-Path $scanDir 'tree'
New-Item -ItemType Directory -Path $tree | Out-Null
$paths = git -c core.quotepath=false ls-files --cached --others --exclude-standard | Select-Object -Unique
if ($LASTEXITCODE -ne 0) { throw 'Could not list repository files' }
foreach ($path in $paths) {
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        $target = Join-Path $tree $path
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
        Copy-Item -LiteralPath $path -Destination $target -ErrorAction Stop
    }
}
$scanArgs = @('--config', $config, '--gitleaks-ignore-path', $scanDir, '--ignore-gitleaks-allow', '--redact=100', '--exit-code', '23')
& $gitleaks dir @scanArgs $tree
$worktreeResult = $LASTEXITCODE
& $gitleaks git @scanArgs '--log-opts=--full-history -m HEAD' .
$historyResult = $LASTEXITCODE
if ($worktreeResult -ne 0 -or $historyResult -ne 0) {
    throw "Gitleaks failed (file scan $worktreeResult, history scan $historyResult). Exit 23 means findings."
}
```


## Milestone 1 production deployment

The [Pages workflow](.github/workflows/deploy.yml) runs when a push to
`main` changes `website/`. The preparation job checks out the exact push
commit and uploads only the static website files. It does not execute product
scripts. The production job uses the protected `github-pages` environment and
publishes the same run's artifact. The workflow serializes production runs.
The official upload action excludes hidden files, and the workflow rejects
symbolic links and hard links from the site.

### Configure GitHub before the first deployment

1. Open **Settings > Environments > github-pages**. If the environment is
   missing, click **New environment**, enter `github-pages`, and click
   **Configure environment**.
2. Enable **Required reviewers** and select **ChrisDragoi**, the human
   repository owner, as the sole reviewer. Leave **Prevent self-review**
   unchecked so the owner can approve a deployment triggered by their own
   merge in this solo project.
3. Uncheck **Allow administrators to bypass configured protection rules**.
4. Under **Deployment branches and tags**, select **Selected branches and
   tags**. Add a **Branch** rule for exactly `main` and remove any other
   branch or tag rules. Save the environment protection rules.
5. Open **Settings > Pages > Build and deployment > Source** and select
   **GitHub Actions**. Use the repository's existing Pages workflow.
6. Verify all of the above before merging a website change. Keep the existing
   protected PR merge and required **CI Gate** on `main`. The workflow
   verifies the required owner review rule before uploading an artifact.
   Administrator bypass and the branch rule are configured in GitHub settings.

[GitHub environment settings](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
and [Pages publishing source](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site).

### Demonstrate the ticket-to-production flow

1. Open a product issue with acceptance criteria. Run the Coding Agent for
   that issue and confirm its PR links to the issue and includes feature tests.
2. Wait for **CI Gate** on the PR. Run the independent Review Agent against
   the same PR and issue. Check its published exact-commit review and the
   corresponding CI evidence. Merge through the protected GitHub PR after
   the required checks and review are satisfied.
3. In **Actions > Deploy website to GitHub Pages**, open the run for the
   commit that landed on `main`. Confirm that **Prepare website artifact**
   succeeded and **Deploy production** is waiting for review. The artifact
   is retained for seven days.
4. As **ChrisDragoi**, click **Review deployments**, select
   **github-pages**, and click **Approve and deploy**. Include the issue or
   PR number in the approval comment to make the decision easy to trace.
5. After **Deploy production** succeeds, open its environment URL from the
   run or **Deployments > github-pages** and verify the ticket's acceptance
   criteria on the live site.

For the M1 evidence, record the issue and PR links, the PR head SHA, and the
CI run and attempt from the Review Agent's `ci` and `ci_recheck` entries in
`audit/local/executions.jsonl`. Match the Coding Agent entries by issue number
and the Review Agent entries by issue and PR numbers. Link the deployment run
and record its exact `main` SHA, the `github-pages` approval, and the final
environment URL. The deployed SHA is the commit that landed on `main`.
Keep the local audit file private.

GitHub's [workflow review history endpoint](https://docs.github.com/en/rest/actions/workflow-runs#get-the-review-history-for-a-workflow-run)
also exposes the approval state, reviewer, comment, and environment for a
specific deployment run.
