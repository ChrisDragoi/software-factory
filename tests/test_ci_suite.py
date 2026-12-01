"""Exercise feature discovery and outcomes with temporary unittest modules."""

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from run_ci_suite import run_suite


class FeatureSuiteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.features = self.root / "tests/website/features"
        self.output = self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(redirect_stdout(self.output))

    def write_test(self, code, directory=None):
        directory = directory if directory is not None else self.features
        directory.mkdir(parents=True, exist_ok=True)
        module = f"test_feature_{uuid4().hex}.py"
        (directory / module).write_text(code, encoding="utf-8")

    def test_missing_and_empty_feature_directories_pass(self):
        self.assertEqual(run_suite("features", self.root), 0)
        self.features.mkdir(parents=True)
        self.assertEqual(run_suite("features", self.root), 0)

    def test_discovers_earlier_and_nested_feature_tests(self):
        nested = self.features / f"earlier_{uuid4().hex}"
        nested.mkdir(parents=True)
        (nested / "__init__.py").touch()
        for directory in (self.features, nested):
            self.write_test(
                "import unittest\n"
                "class Feature(unittest.TestCase):\n"
                "    def test_acceptance(self):\n"
                "        self.assertEqual(2 + 2, 4)\n",
                directory,
            )
        self.assertEqual(run_suite("features", self.root), 0)
        self.assertIn("Ran 2 tests", self.output.getvalue())

    def test_failing_feature_fails_the_suite(self):
        self.write_test(
            "import unittest\n"
            "class Feature(unittest.TestCase):\n"
            "    def test_acceptance(self):\n"
            "        self.fail('missing acceptance behavior')\n"
        )
        self.assertEqual(run_suite("features", self.root), 1)

    def test_skipped_feature_fails_the_suite(self):
        self.write_test(
            "import unittest\n"
            "class Feature(unittest.TestCase):\n"
            "    @unittest.skip('not implemented')\n"
            "    def test_acceptance(self):\n"
            "        self.fail('missing acceptance behavior')\n"
        )
        self.assertEqual(run_suite("features", self.root), 4)

    def test_skipped_class_setup_fails_the_suite(self):
        self.write_test(
            "import unittest\n"
            "class Feature(unittest.TestCase):\n"
            "    @classmethod\n"
            "    def setUpClass(cls):\n"
            "        raise unittest.SkipTest('unavailable setup')\n"
            "    def test_acceptance(self):\n"
            "        pass\n"
        )
        self.assertEqual(run_suite("features", self.root), 4)

    def test_module_without_tests_fails_the_suite(self):
        self.write_test("# No test cases\n")
        self.assertEqual(run_suite("features", self.root), 1)

    def test_nested_module_without_package_fails_the_suite(self):
        self.write_test("# No discovery through this directory\n", self.features / "unpackaged")
        self.assertEqual(run_suite("features", self.root), 1)
