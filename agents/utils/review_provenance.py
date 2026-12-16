"""Verify stage provenance against Git objects and a trusted orchestration audit."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

from .ci_evidence import CiEvidenceError
from .ci_recovery import protect_feature_tests
from .git_transport import GitTransportError, run_git
from .github_client import PullRequest
from .product_paths import FEATURES, product_root, safe_component


_SHA = re.compile(r"[0-9a-f]{40}")
_ATTEMPT = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
_AUDIT_LIMIT = 32 * 1024 * 1024
_PATCH_LIMIT = 200_000
_STAGE_STEPS = {"feedback", "ci_recovery", "validation", "commit", "push"}
Git = Callable[..., str]


class ProvenanceError(RuntimeError):
    """Review cannot proceed because stage evidence could not be verified."""


@dataclass(frozen=True)
class ChangeStage:
    kind: str
    commit: str
    parents: tuple[str, ...]
    recovery_patch: str | None = None
    changed_paths: tuple[str, ...] = ()
    attempt_id: str | None = None
    failed_run_id: int | None = None
    failed_run_attempt: int | None = None
    recovery_base_sha: str | None = None


@dataclass(frozen=True)
class ReviewProvenance:
    head_sha: str
    tested_sha: str
    base_sha: str
    merge_base_sha: str
    full_patch: str
    history: tuple[ChangeStage, ...]


def _sha(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _id(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def _unique_pairs(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate audit key")
        result[key] = value
    return result


def _revision_records(path: Path, issue: int, pr: int) -> dict[str, list[dict]]:
    try:
        try:
            with path.open("rb") as stream:
                raw = stream.read(_AUDIT_LIMIT + 1)
        except FileNotFoundError:
            return {}
        if len(raw) > _AUDIT_LIMIT or raw and not raw.endswith(b"\n"):
            raise ValueError("Incomplete audit snapshot")
        groups = defaultdict(list)
        for line in raw.splitlines():
            entry = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_pairs)
            if not isinstance(entry, dict):
                raise ValueError("Invalid audit entry")
            if entry.get("agent") != "coding" or entry.get("action") != "revise_pull_request":
                continue
            if entry.get("pr_number") != pr or entry.get("step") not in _STAGE_STEPS:
                continue
            if entry.get("issue_number") != issue or type(entry.get("dry_run")) is not bool:
                raise ValueError("Invalid revision identity")
            if entry["dry_run"]:
                continue
            attempt = entry.get("revision_attempt_id")
            if not isinstance(attempt, str) or not _ATTEMPT.fullmatch(attempt):
                raise ValueError("Invalid revision attempt")
            groups[attempt].append(entry)
        return groups
    except (OSError, ValueError, RecursionError):
        raise ProvenanceError("The trusted revision audit is unreadable, malformed, or truncated.") from None


def _published_revisions(groups: dict, git: Git, base: str, expected: dict[str, str]) -> dict[str, tuple]:
    published = {}
    for attempt, records in groups.items():
        steps = [entry["step"] for entry in records]
        pushes = [entry for entry in records if entry["step"] == "push" and entry.get("status") == "succeeded"]
        if not pushes:
            continue
        if steps not in (
            ["feedback", "validation", "commit", "push"],
            ["feedback", "ci_recovery", "validation", "commit", "push"],
        ) or any(entry.get("status") != "succeeded" for entry in records):
            raise ProvenanceError("Published revision has an incomplete or inconsistent audit trail.")
        result, parent = pushes[0].get("resulting_commit_sha"), pushes[0].get("previous_commit_sha")
        if (
            not _sha(result) or not _sha(parent)
            or any(entry.get("previous_commit_sha") != parent for entry in records)
            or records[-2].get("resulting_commit_sha") != result
            or result in published
        ):
            raise ProvenanceError("Published revision has inconsistent commit identities.")
        if result not in expected:
            # Previously published revisions can now be part of main. Require
            # positive Git proof before excluding them from this PR's history.
            if git("merge-base", result, base).strip() != result:
                raise ProvenanceError("Published revision is outside the verified PR history.")
            continue
        if expected[result] != parent:
            raise ProvenanceError("Published revision does not match its actual Git parent.")
        feedback, *later = records
        review_id = feedback.get("review_id")
        if "ci_recovery" in steps:
            run, run_attempt = later[0].get("run_id"), later[0].get("run_attempt")
            recovery_base = pushes[0].get("recovery_base_sha")
            if (
                not _id(run) or not _id(run_attempt)
                or any((entry.get("run_id"), entry.get("run_attempt")) != (run, run_attempt) for entry in later)
                or (recovery_base is not None and (
                    not _sha(recovery_base) or git("merge-base", recovery_base, base).strip() != recovery_base
                    or any(entry.get("recovery_base_sha") != recovery_base for entry in records[-2:])
                ))
            ):
                raise ProvenanceError("CI recovery has inconsistent audit or base metadata.")
            published[result] = (attempt, run, run_attempt, recovery_base)
        else:
            if not _id(review_id) or any(
                entry.get("review_id") != review_id
                or any(key in entry for key in ("run_id", "run_attempt", "recovery_base_sha"))
                for entry in records
            ):
                raise ProvenanceError("Ordinary revision is missing trusted review metadata or contains CI recovery data.")
            published[result] = (attempt, None, None, None)
    if published.keys() != expected.keys():
        raise ProvenanceError("Trusted audit is missing a published revision for the verified PR history.")
    return published


def _tree(git: Git, commit: str) -> set[str]:
    return set(filter(None, git("ls-tree", "-r", "--name-only", "-z", commit, "--", FEATURES).split("\0")))


def _paths(git: Git, before: str, after: str) -> set[str]:
    return set(filter(None, git("diff", "--no-renames", "--name-only", "-z", before, after, "--").split("\0")))


def _patch(git: Git, before: str, after: str) -> str:
    result = git("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--full-index",
                 before, after, "--")
    if len(result) > _PATCH_LIMIT:
        raise ProvenanceError("A verified Git patch exceeds the review size limit.")
    return result


def _allowed(path: str) -> bool:
    return product_root(path) is not None and all(safe_component(part) for part in path.split("/"))


def _check_recovery(git: Git, parent: str, commit: str, base: str, paths: set[str], *, legacy: bool) -> None:
    if not paths or any(not _allowed(path) for path in paths):
        raise ProvenanceError("Verified recovery violates the product path policy.")
    raw = git("diff", "--raw", "--no-renames", "-z", parent, commit, "--").rstrip("\0").split("\0")
    if len(raw) != 2 * len(paths) or set(raw[1::2]) != paths:
        raise ProvenanceError("Cannot verify recovery file modes.")
    regular = {"000000", "100644", "100755"}
    for record in raw[::2]:
        fields = record.removeprefix(":").split()
        if len(fields) != 5:
            raise ProvenanceError("Cannot verify recovery file modes.")
        old_mode, new_mode = fields[:2]
        if {old_mode, new_mode} - regular or (
            old_mode != "000000" and new_mode != "000000" and old_mode != new_mode
        ):
            raise ProvenanceError("Verified recovery changes a product file type or executable mode.")
    feature_paths = {path for path in paths if product_root(path) == FEATURES}
    if not feature_paths:
        return
    merge_base = git("merge-base", "--all", base, parent).strip()
    if not _sha(merge_base):
        raise ProvenanceError("Cannot verify a unique recovery merge base.")
    base_paths = {path.casefold() for path in _tree(git, base) | _tree(git, merge_base)}
    if legacy:
        # Legacy logs lack the exact main tip. Include former upstream names
        # so a later base deletion cannot make a historical path eligible.
        older = git("log", "--full-history", "-m", "--no-renames", "--format=", "--name-only",
                    "-z", base, "--", FEATURES)
        base_paths.update(path.casefold() for path in older.split("\0") if path)
    if any(path.casefold() in base_paths for path in feature_paths):
        raise ProvenanceError("Verified recovery changes a protected base feature file.")
    before, after = {}, {}
    for revision, files in ((parent, before), (commit, after)):
        tree = _tree(git, revision)
        needed = (feature_paths | {
            f"{directory.as_posix()}/__init__.py"
            for path in feature_paths for directory in Path(path).parents
        }) & tree
        for path in needed:
            listing = git("ls-tree", revision, "--", path)
            if not listing.startswith(("100644 blob ", "100755 blob ")):
                raise ProvenanceError("Verified recovery contains a non-regular feature file.")
            files[Path(path)] = git("show", f"{revision}:{path}").encode("utf-8")
    try:
        protect_feature_tests(before, after, base_paths)
    except CiEvidenceError as error:
        raise ProvenanceError(f"Verified recovery violates the feature-test policy. {error}") from None


def verify_provenance(
    git: Git, *, head: str, tested: str, issue: int, pr: int, audit_path: Path, pr_paths: set[str],
) -> ReviewProvenance:
    """Verify provenance using an isolated Git reader and a trusted audit snapshot."""
    if not _sha(head) or not _sha(tested):
        raise ProvenanceError("Invalid head or tested commit identity for provenance.")
    identity = git("rev-list", "--parents", "-n", "1", tested).split()
    if len(identity) != 3 or identity[0] != tested or identity[2] != head or not _sha(identity[1]):
        raise ProvenanceError("The tested merge does not bind the reviewed head and base.")
    base = identity[1]
    merge_base = git("merge-base", "--all", base, head).strip()
    if not _sha(merge_base):
        raise ProvenanceError("Cannot verify a unique PR merge base.")
    lines = git("rev-list", "--first-parent", "--reverse", "--parents", "--max-count=501",
                head, "--not", base).splitlines()
    if not 0 < len(lines) <= 500:
        raise ProvenanceError("PR history is empty or exceeds the supported size.")
    history = []
    expected = {}
    for line in lines:
        commit, *parents = line.split()
        if not all(map(_sha, (commit, *parents))) or len(parents) not in (1, 2):
            raise ProvenanceError("PR history contains an unsupported commit relationship.")
        if history and parents[0] != history[-1].commit:
            raise ProvenanceError("PR first-parent history is discontinuous.")
        if len(parents) == 2:
            if (
                not history or git("merge-base", parents[1], base).strip() != parents[1]
                or git("merge-base", parents[0], parents[1]).strip() == parents[1]
            ):
                raise ProvenanceError("PR merge does not incorporate verified upstream history.")
            kind = "upstream_merge"
        elif not history:
            if git("merge-base", parents[0], base).strip() != parents[0]:
                raise ProvenanceError("Cannot verify the initial implementation's base.")
            kind = "initial_implementation"
        else:
            kind = "revision"
            expected[commit] = parents[0]
        changed = tuple(sorted(_paths(git, parents[0], commit)))
        history.append(ChangeStage(kind, commit, tuple(parents), changed_paths=changed))
    if history[-1].commit != head:
        raise ProvenanceError("PR history does not end at the reviewed head.")
    if _paths(git, merge_base, head) != pr_paths:
        raise ProvenanceError("GitHub file listing and the exact Git PR diff disagree.")
    published = _published_revisions(_revision_records(audit_path, issue, pr), git, base, expected)
    for index, stage in enumerate(history):
        if stage.commit not in published:
            continue
        attempt, run, run_attempt, recovery_base = published[stage.commit]
        if run is None:
            history[index] = ChangeStage(
                "ordinary_revision", stage.commit, stage.parents,
                changed_paths=stage.changed_paths, attempt_id=attempt,
            )
            continue
        parent = stage.parents[0]
        paths = set(stage.changed_paths)
        # Older audit entries lack a recorded base tip. Use the tested base as
        # a conservative protection boundary for those revisions.
        policy_base = recovery_base or base
        _check_recovery(git, parent, stage.commit, policy_base, paths, legacy=recovery_base is None)
        history[index] = ChangeStage(
            "ci_recovery", stage.commit, stage.parents, _patch(git, parent, stage.commit),
            tuple(sorted(paths)), attempt, run, run_attempt, recovery_base,
        )
    return ReviewProvenance(head, tested, base, merge_base, _patch(git, merge_base, head), tuple(history))


def collect_provenance(
    pr: PullRequest, repository: str, *, issue: int, tested: str, audit_path: Path, pr_paths: set[str],
) -> ReviewProvenance:
    """Fetch GitHub's tested merge without checking out or executing any PR files."""
    if (
        not isinstance(repository, str) or not _REPOSITORY.fullmatch(repository)
        or repository.split("/")[1] in {".", ".."}
        or not isinstance(pr.base_repository, str) or pr.base_repository.casefold() != repository.casefold()
        or not _id(pr.number) or not _sha(tested) or tested != pr.merge_commit_sha
    ):
        raise ProvenanceError("Cannot scope Git provenance to the tested repository and PR.")
    try:
        with TemporaryDirectory(prefix="software-factory-provenance-") as directory:
            source = Path(directory)
            hooks = source / "hooks"
            hooks.mkdir()

            def git(*args: str) -> str:
                return run_git(source, hooks, *args)

            git("init", "--bare", "--quiet", "--template=")
            git("fetch", "--no-tags", "--no-recurse-submodules", f"https://github.com/{repository}.git",
                f"refs/pull/{pr.number}/merge")
            if git("rev-parse", "--verify", "FETCH_HEAD").strip() != tested:
                raise ProvenanceError("GitHub's tested merge changed while collecting provenance.")
            return verify_provenance(
                git, head=pr.head_sha, tested=tested, issue=issue, pr=pr.number,
                audit_path=audit_path, pr_paths=pr_paths,
            )
    except GitTransportError:
        raise ProvenanceError("Could not retrieve or verify the exact Git objects for the PR.") from None
