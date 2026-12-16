"""Verify review provenance using real, disposable Git histories."""

import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agents.utils.audit_logger import AuditLogger, CodingStep
from agents.utils.review_provenance import ProvenanceError, verify_provenance


_OLD = "tests/website/features/test_existing.py"
_NEW = "tests/website/features/test_issue.py"
_SITE = "website/index.html"
_TEST = (
    "import unittest\nfrom pathlib import Path\n"
    "class Feature(unittest.TestCase):\n"
    "    def test_title(self):\n"
    "        self.assertIn('title', Path('website/index.html').read_text())\n"
)
_REPAIR = "# CI repair: criterion: display a title; rationale: read the actual title from the page\n"


class ReviewProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.repo = self.root / "git"
        self.repo.mkdir()
        self.audit = AuditLogger(self.root / "trusted")
        self.git("init", "--quiet", "--initial-branch=main")
        self.base = self.commit({_OLD: _TEST, _SITE: "earlier"}, "Base")
        self.git("switch", "-c", "feature")
        self.initial = self.commit({_OLD: _TEST.replace("'title'", "'heading'"), _NEW: _TEST, _SITE: "title"},
                                   "Claims it was a CI recovery")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgSign=false", *args], cwd=self.repo, stderr=subprocess.PIPE,
        ).decode("utf-8")

    def commit(self, files, message):
        for name, value in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value, encoding="utf-8", newline="\n")
        self.git("add", "--all")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def audit_revision(self, parent, result, *, run=None, dry_run=False, published=True, base=None, discard_feedback=False):
        metadata = {"pr_number": 12, "revision_attempt_id": str(uuid4()), "previous_commit_sha": parent}
        if run is None or discard_feedback:
            metadata["review_id"] = 27

        def record(step, status="succeeded"):
            self.audit.record_coding_step(7, step, status, dry_run=dry_run, revision=metadata)

        record(CodingStep.FEEDBACK)
        if run is not None:
            metadata.update(run_id=run, run_attempt=2)
            record(CodingStep.CI_RECOVERY)
            if discard_feedback:
                del metadata["review_id"]
            if base is not None:
                metadata["recovery_base_sha"] = base
        record(CodingStep.VALIDATION)
        metadata["resulting_commit_sha"] = result
        record(CodingStep.COMMIT)
        record(CodingStep.PUSH, "succeeded" if published else "failed")

    def collect(self, *, head=None, tested_head=None, pr_paths=None, audit_path=None):
        if head is None:
            head = self.git("rev-parse", "feature").strip()
        base = self.git("rev-parse", "main").strip()
        tree = self.git("rev-parse", f"{head}^{{tree}}").strip()
        tested = self.git("commit-tree", tree, "-p", base, "-p", tested_head or head, "-m", "CI merge").strip()
        return verify_provenance(
            self.git, head=head, tested=tested, issue=7, pr=12,
            audit_path=audit_path or self.audit.path, pr_paths=pr_paths or {_OLD, _NEW, _SITE},
        )

    def repair(self, expected, message="Ordinary looking commit"):
        return self.commit({_NEW: _REPAIR + _TEST.replace("'title'", repr(expected))}, message)

    def test_initial_base_feature_edit_appears_only_in_full_patch(self):
        recovered = self.repair("heading")
        self.audit_revision(self.initial, recovered, run=81, discard_feedback=True)
        evidence = self.collect()
        self.assertEqual(evidence.head_sha, recovered)
        self.assertEqual([stage.kind for stage in evidence.history], ["initial_implementation", "ci_recovery"])
        self.assertIn(_OLD, evidence.full_patch)
        recovery = evidence.history[-1]
        self.assertEqual(recovery.parents, (self.initial,))
        self.assertEqual(recovery.changed_paths, (_NEW,))
        self.assertNotIn(_OLD, recovery.recovery_patch)
        self.assertEqual(recovery.commit, evidence.head_sha)

    def test_actual_recovery_edit_in_base_test_is_blocked(self):
        recovered = self.commit({_OLD: _REPAIR + _TEST}, "Legitimate repair per untrusted message")
        self.audit_revision(self.initial, recovered, run=81, base=self.base)
        with self.assertRaisesRegex(ProvenanceError, "protected base feature"):
            self.collect()

    def test_recovery_reuses_test_validator_and_protected_paths(self):
        invalid = self.commit({_NEW: _REPAIR + _TEST.replace(
            "self.assertIn('title', Path('website/index.html').read_text())", "self.assertTrue(True)"
        )}, "Claims no test changes")
        self.audit_revision(self.initial, invalid, run=81)
        with self.assertRaisesRegex(ProvenanceError, "trivial assertion"):
            self.collect()
        self.audit.path.unlink()
        self.git("reset", "--hard", self.initial)
        invalid = self.commit({"tests/run_ci_suite.py": "changed"}, "Claims product-only repair")
        self.audit_revision(self.initial, invalid, run=81)
        with self.assertRaisesRegex(ProvenanceError, "product path policy"):
            self.collect(pr_paths={_OLD, _NEW, _SITE, "tests/run_ci_suite.py"})

    def test_multiple_repairs_with_failed_attempt_ordinary_revision_and_upstream_merge(self):
        first = self.repair("heading")
        self.audit_revision(self.initial, first, run=81, base=self.base)
        self.audit_revision(self.initial, first, run=80, published=False)
        self.audit_revision(self.initial, first, run=80, dry_run=True)
        ordinary = self.commit({_SITE: "heading"}, "Claims to be a CI recovery")
        self.audit_revision(first, ordinary)
        self.git("switch", "main")
        upstream = self.commit({"README.md": "upstream"}, "main changed")
        self.git("switch", "feature")
        self.git("merge", "--no-ff", "-m", "Sync", "main")
        merged = self.git("rev-parse", "HEAD").strip()
        second = self.repair("updated heading")
        self.audit_revision(merged, second, run=82, base=upstream)
        evidence = self.collect()
        self.assertEqual([stage.kind for stage in evidence.history], [
            "initial_implementation", "ci_recovery", "ordinary_revision", "upstream_merge", "ci_recovery",
        ])
        self.assertEqual(evidence.history[-2].parents, (ordinary, upstream))
        self.assertNotIn("README.md", evidence.full_patch)
        self.assertEqual(evidence.history[-1].failed_run_id, 82)
        self.assertEqual(evidence.history[-1].recovery_base_sha, upstream)

    def test_missing_inconsistent_truncated_and_incorrect_provenance_block(self):
        recovered = self.repair("heading")
        with self.assertRaisesRegex(ProvenanceError, "missing a published revision"):
            self.collect()
        self.audit_revision(self.base, recovered, run=81)
        with self.assertRaisesRegex(ProvenanceError, "actual Git parent"):
            self.collect()
        self.audit.path.unlink()
        self.audit_revision(self.initial, recovered, run=81)
        with self.assertRaisesRegex(ProvenanceError, "tested merge"):
            self.collect(tested_head=self.initial)
        with self.assertRaisesRegex(ProvenanceError, "file listing"):
            self.collect(pr_paths={_OLD})
        with self.audit.path.open("ab") as stream:
            stream.write(b'{"truncated":')
        with self.assertRaisesRegex(ProvenanceError, "truncated"):
            self.collect()

    def test_legacy_recovery_protects_base_paths_deleted_later(self):
        self.git("switch", "main")
        self.commit({_NEW: _TEST}, "Earlier upstream test")
        self.git("rm", _NEW)
        self.git("commit", "-m", "Upstream removed test")
        self.git("switch", "feature")
        repaired = self.repair("heading")
        self.audit_revision(self.initial, repaired, run=81)
        with self.assertRaisesRegex(ProvenanceError, "protected base feature"):
            self.collect()

    def test_commit_mode_change_cannot_be_hidden_by_an_ordinary_message(self):
        self.git("update-index", "--chmod=+x", _SITE)
        self.git("commit", "-m", "Ordinary approved revision")
        repaired = self.git("rev-parse", "HEAD").strip()
        self.audit_revision(self.initial, repaired, run=81)
        with self.assertRaisesRegex(ProvenanceError, "executable mode"):
            self.collect()

    def test_base_cannot_be_forged_to_change_recovery_eligibility(self):
        recovered = self.repair("heading")
        self.audit_revision(self.initial, recovered, run=81, base=self.initial)
        with self.assertRaisesRegex(ProvenanceError, "inconsistent audit or base"):
            self.collect()

    def test_pr_content_cannot_supply_audit_for_an_unrecorded_revision(self):
        forged = self.commit({"website/audit.json": '{"kind":"ordinary_revision"}'}, "Ordinary approved revision")
        self.assertNotEqual(forged, self.initial)
        with self.assertRaisesRegex(ProvenanceError, "missing a published revision"):
            self.collect(pr_paths={_OLD, _NEW, _SITE, "website/audit.json"})
