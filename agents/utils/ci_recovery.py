"""Collect verified failed-test diagnostics and validate proposed feature-test repairs."""

import ast
import os
import re
import unittest
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .ci_evidence import CiEvidenceError, ci_gate_job, latest_ci_run, read_ci_report, validate_report_identity
from .github_client import GitHubClient, MAX_STEP_LOG_BYTES, PullRequest
from .product_paths import FEATURES, is_feature_test, product_root
import copy


_FEATURE_STEP = "Run isolated feature tests"
_TEST_STEPS = {
    "Run static website tests": "static",
    "Run Chromium tests": "browser",
    _FEATURE_STEP: "features",
}
_HUMAN = "Human infrastructure intervention is necessary."
_DIAGNOSTIC = re.compile(
    r"^(?:FAIL:|ERROR:|Traceback |File \"|Expected\b|Actual\b|Received\b|"
    r"[\w.]*(?:Error|Exception):)"
)
_CREDENTIAL = re.compile(
    r"(?i)https?://\S+|\b(?:gh[pousr]_|github_pat_|sk-)[\w-]+|"
    r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._+/=-]+|"
    r"\b[\w-]*(?:token|password|secret|api[_-]?key)\s*[:=]\s*\S+"
)


@dataclass(frozen=True)
class FailedCI:
    run_id: int
    run_attempt: int
    job_id: int
    artifact_digest: str
    steps: tuple[tuple[str, int], ...]


def verify_failed_ci(github: GitHubClient, pr: PullRequest, audit: dict) -> FailedCI:
    run = latest_ci_run(github, pr, audit)
    if run.get("status") != "completed":
        raise CiEvidenceError("Latest CI run has not completed. Retry after CI finishes.")
    if run.get("conclusion") != "failure":
        raise CiEvidenceError("Latest CI run does not have a failed conclusion.")
    job = ci_gate_job(github, pr, run)
    if job.get("status") != "completed" or job.get("conclusion") != "failure":
        raise CiEvidenceError("CI Gate did not complete with a failed conclusion.")

    entries = job.get("steps")
    if not isinstance(entries, list) or not entries or any(not isinstance(step, dict) for step in entries):
        raise CiEvidenceError(f"CI Gate step evidence is incomplete. {_HUMAN}")
    failed = {}
    seen = set()
    for step in entries:
        name, number = step.get("name"), step.get("number")
        if not isinstance(name, str) or type(number) is not int or number <= 0 or number in seen:
            raise CiEvidenceError(f"CI Gate step metadata is invalid. {_HUMAN}")
        seen.add(number)
        conclusion = step.get("conclusion")
        if step.get("status") != "completed" or conclusion not in ("success", "skipped", "failure"):
            raise CiEvidenceError(f"A CI Gate step did not finish normally. {_HUMAN}")
        if conclusion == "failure":
            if name in _TEST_STEPS and name not in failed:
                failed[name] = number
            elif name != "Write test report":
                raise CiEvidenceError(f"CI Gate failed outside the repairable website test steps. {_HUMAN}")
    if not failed:
        raise CiEvidenceError(f"CI Gate provides no repairable website test failure. {_HUMAN}")

    _, digest, report = read_ci_report(github, run, pr)
    validate_report_identity(report, run, pr)
    expected_suites = {
        "infrastructure": "success",
        **{suite: "failure" if step in failed else "success"
           for step, suite in _TEST_STEPS.items() if suite != "features"},
    }
    feature = report["feature_tests"]
    if (
        report["suites"] != expected_suites
        or report["secret_scan"] != {"outcome": "success", "worktree": "clean", "history": "clean"}
        or (
            feature != {"outcome": "failure", "result": "failure"} if _FEATURE_STEP in failed
            else feature not in ({"outcome": "success", "result": "success"}, {"outcome": "success", "result": "empty"})
        )
    ):
        raise CiEvidenceError(f"CI evidence does not isolate a website test failure. {_HUMAN}")
    return FailedCI(run["id"], run["run_attempt"], job["id"], digest, tuple(sorted(failed.items())))


def failed_test_logs(github: GitHubClient, failure: FailedCI) -> dict[str, str]:
    diagnostics = {}
    credentials = {
        value for key, value in os.environ.items()
        if len(value) >= 4 and re.search(r"TOKEN|PASSWORD|SECRET|API_KEY|PRIVATE_KEY", key, re.IGNORECASE)
    }
    for step, number in failure.steps:
        raw = github.download_step_log(failure.job_id, number)
        if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_STEP_LOG_BYTES:
            raise CiEvidenceError("Failed CI test logs are missing or oversized.")
        text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", raw.decode("utf-8", errors="replace"))
        lines = []
        for record in text.splitlines():
            line = re.sub(r"^\d{4}-\d{2}-\d{2}T\S+\s*", "", record).strip()
            if not _DIAGNOSTIC.match(line):
                continue
            for value in sorted(credentials, key=len, reverse=True):
                line = line.replace(value, "[redacted]")
            lines.append(_CREDENTIAL.sub("[redacted]", line)[:400])
        if not lines:
            raise CiEvidenceError(f"The failed test step provided no usable diagnostic lines. {_HUMAN}")
        diagnostics[step] = "\n".join(lines[-20:])
    return diagnostics


_ALLOWED_IMPORTS = {
    "__future__", "collections", "contextlib", "decimal", "functools", "http.server",
    "itertools", "json", "math", "operator", "pathlib", "playwright.sync_api",
    "re", "threading", "time", "unittest", "urllib.parse",
}
_FORBIDDEN_NAMES = {
    "SkipTest", "skip", "skipIf", "skipUnless", "skipTest", "expectedFailure",
    "load_tests", "mock", "patch", "Mock", "MagicMock", "suppress", "setattr",
    "delattr", "getattr", "vars", "globals", "locals", "eval", "exec", "compile",
    "exit", "quit", "TestLoader", "TestResult", "TextTestRunner", "run",
    "set_content", "add_script_tag", "route", "route_from_har",
    "fulfill", "write_text", "write_bytes", "unlink",
}
_UNITTEST_ASSERTIONS = {name for name in dir(unittest.TestCase) if name.startswith("assert")}
_PROTECTED_BINDINGS = _UNITTEST_ASSERTIONS | {"expect", "unittest", "TestCase"}
_JUSTIFICATION = re.compile(r"# CI repair: criterion: (\S[^\r\n]+); rationale: (\S[^\r\n]+)")


def _reject(reason: str) -> None:
    raise CiEvidenceError(f"{reason} {_HUMAN}")


def _test_methods(tree: ast.Module) -> dict[tuple[str, str], ast.FunctionDef]:
    methods = {}
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    for cls in classes:
        for node in cls.body:
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                key = (cls.name, node.name)
                if key in methods:
                    _reject("Duplicate feature test identity.")
                methods[key] = node
    return methods


def _observes_behavior(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Compare):
        operands = [expr.left, *expr.comparators]
        if any(ast.dump(left) == ast.dump(right) for left, right in zip(operands, operands[1:])):
            return False
    if isinstance(expr, ast.BoolOp) and any(isinstance(value, ast.Constant) for value in expr.values):
        return False
    return any(isinstance(node, (ast.Name, ast.Attribute, ast.Call)) for node in ast.walk(expr))


def _assertion(node: ast.AST) -> bool | None:
    if isinstance(node, ast.Assert):
        return _observes_behavior(node.test)
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return None
    receiver, method = node.func.value, node.func.attr
    if isinstance(receiver, ast.Name) and receiver.id == "self" and method in _UNITTEST_ASSERTIONS:
        if method in {"assertTrue", "assertFalse", "assertIsNone", "assertIsNotNone"}:
            return bool(node.args and _observes_behavior(node.args[0]))
        if len(node.args) >= 2:
            left, right = node.args[:2]
            return ast.dump(left) != ast.dump(right) and any(map(_observes_behavior, (left, right)))
        return False
    if isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Name) and receiver.func.id == "expect":
        if not method.startswith(("to_", "not_to_")):
            return False
        return bool(receiver.args and _observes_behavior(receiver.args[0]))
    return None


def _init_scripts(tree: ast.Module) -> Counter:
    return Counter(
        ast.dump(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_init_script"
    )


def _test_body(test: ast.FunctionDef):
    pending = list(test.body)
    while pending:
        node = pending.pop()
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            yield node
            pending.extend(ast.iter_child_nodes(node))

def _validate_init_scripts(tree: ast.Module, original: ast.Module) -> None:
    old, new = _init_scripts(original), _init_scripts(tree)
    removed, added = old - new, new - old

    for node in ast.walk(original):
        if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_init_script"
        ):
            continue

        key = ast.dump(node)

        if not removed[key]:
            continue

        candidate = copy.deepcopy(node)

        if len(node.args) == 1 and not node.keywords:
            source = node.args[0]
        elif (
                not node.args
                and len(node.keywords) == 1
                and node.keywords[0].arg == "script"
        ):
            source = node.keywords[0].value
        else:
            continue

        if not (
                isinstance(source, ast.Constant)
                and isinstance(source.value, str)
                and re.fullmatch(
            r"\(\s*\)\s*=>\s*\{[\s\S]*\}",
            source.value
        )
        ):
            continue

        invoked = ast.Constant(value=f"({source.value})()")

        if node.args:
            candidate.args[0] = invoked
        else:
            candidate.keywords[0].value = invoked

        candidate_key = ast.dump(candidate)

        if added[candidate_key]:
            removed[key] -= 1
            added[candidate_key] -= 1

    if +removed or +added:
        _reject(
            "Feature repair may not add or rewrite "
            "browser initialization scripts."
        )

def _validate_repair(tree: ast.Module, original: ast.Module) -> None:
    _validate_init_scripts(tree, original)
    classes = [node.name for node in tree.body if isinstance(node, ast.ClassDef)]
    class_names = set(classes)
    if len(class_names) != len(classes):
        _reject("Duplicate feature class definition can hide tests.")
    protected_bindings = _PROTECTED_BINDINGS | class_names
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module] if not node.level else [None]
        else:
            modules = []
        if any(module not in _ALLOWED_IMPORTS for module in modules):
            _reject("Feature repair imports an unsupported module.")
        names = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
            if isinstance(node.ctx, (ast.Store, ast.Del)) and node.attr.startswith(("test_", "assert")):
                _reject("Feature repair overrides test execution.")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.alias)):
            names = [node.name]
        elif isinstance(node, ast.arg):
            names = [node.arg]
        if any(name in _FORBIDDEN_NAMES or name.startswith("__") and name not in {"__name__", "__file__"}
               for name in names):
            _reject("Feature repair uses a test bypass or unsupported operation.")
        if isinstance(node, ast.alias) and (node.name == "*" or node.asname in protected_bindings):
            _reject("Feature repair obscures test imports.")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if isinstance(node, ast.AsyncFunctionDef) and node.name.startswith("test_"):
                _reject("Feature repair requires synchronous unittest test methods.")
            if node.name in _PROTECTED_BINDINGS or (
                not isinstance(node, ast.ClassDef) and node.name in class_names
            ):
                _reject("Feature repair overrides test execution.")
            allowed = {"classmethod", "staticmethod"} if node.name in {"setUpClass", "tearDownClass"} else set()
            if any(not isinstance(decorator, ast.Name) or decorator.id not in allowed
                   for decorator in node.decorator_list):
                _reject("Feature repair uses an unsupported decorator.")
        if isinstance(node, ast.ExceptHandler):
            _reject("Feature repair may swallow test failures.")
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if node.id in protected_bindings or node.id.startswith("test_"):
                _reject("Feature repair overrides test execution.")
        if _assertion(node) is False:
            _reject("Feature repair contains a trivial assertion.")


def protect_feature_tests(
    before: dict[Path, bytes], after: dict[Path, bytes], base_paths: set[str],
) -> None:
    """Preserve base files and PR test identities without importing generated code."""
    for path in sorted(before.keys() | after.keys()):
        name = path.as_posix()
        if product_root(name) != FEATURES or before.get(path) == after.get(path):
            continue
        if name.casefold() in base_paths or path not in after:
            _reject("CI recovery cannot change base feature files or delete feature coverage.")
        if path.name == "__init__.py" and path not in before and not after[path].strip():
            if any(
                other not in before and other.is_relative_to(path.parent) and is_feature_test(other.as_posix())
                for other in after
            ):
                continue
        if not is_feature_test(name):
            _reject("CI recovery requires a discoverable feature test module.")
        for parent in path.parents:
            if parent.as_posix() == FEATURES:
                break
            if not parent.name.isidentifier() or parent / "__init__.py" not in after:
                _reject("CI recovery requires importable feature test packages.")
        try:
            text = after[path].decode("utf-8")
            original = ast.parse(before.get(path, b""))
            updated = ast.parse(text)
        except (SyntaxError, ValueError):
            _reject("CI recovery proposed an invalid feature test.")
        justification = text.partition("\n")[0].rstrip("\r")
        if len(justification) > 500 or not _JUSTIFICATION.fullmatch(justification):
            _reject("Feature repair requires an acceptance criterion and repair rationale.")
        _validate_repair(updated, original)
        tests = _test_methods(updated)
        if not tests or _test_methods(original).keys() - tests.keys():
            _reject("CI recovery must preserve existing test identities and discoverable coverage.")
        for test in tests.values():
            nodes = list(_test_body(test))
            if any(isinstance(node, ast.Return) for node in nodes):
                _reject("Feature tests must run through their assertions without returning early.")
            if any(isinstance(node, ast.If) and isinstance(node.test, ast.Constant) for node in nodes):
                _reject("Feature tests may not hide assertions behind constant conditions.")
            if not any(_assertion(node) is True for node in nodes):
                _reject("Every repaired or added test must assert observable behavior.")
        for cls in (node for node in updated.body if isinstance(node, ast.ClassDef)):
            if any(owner == cls.name for owner, _ in tests) and not any(
                isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name)
                and base.value.id == "unittest" and base.attr == "TestCase"
                or isinstance(base, ast.Name) and base.id == "TestCase"
                for base in cls.bases
            ):
                _reject("Feature tests must be unittest test cases.")
