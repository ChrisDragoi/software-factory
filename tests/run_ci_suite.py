"""Run mandatory unittest checks and discover repository feature tests."""

import argparse
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SUITES = {
    "infrastructure": ("tests", "test_*.py"),
    "static": ("tests/website", "test_static.py"),
    "browser": ("tests/website", "test_browser.py"),
    "features": ("tests/website/features", "test_*.py"),
}


def run_suite(name, root=ROOT):
    relative, pattern = SUITES[name]
    directory = root / relative
    if name == "features":
        if directory.exists() and not directory.is_dir():
            print("Feature test root must be a directory.", file=sys.stderr)
            return 1
        candidates = sorted(directory.rglob(pattern))
        if not candidates:
            print("No feature test modules found.")
            return 0
        for path in candidates:
            parents = path.relative_to(directory).parts[:-1]
            if not path.is_file() or not path.stem.isidentifier() or any(
                not (directory.joinpath(*parents[:depth]) / "__init__.py").is_file()
                for depth in range(1, len(parents) + 1)
            ):
                print("Feature tests require importable modules and packages.", file=sys.stderr)
                return 1

    suite = unittest.TestLoader().discover(str(directory), pattern=pattern)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        return 1
    if result.skipped or (name == "features" and result.expectedFailures):
        print("Mandatory suite reported skips or disabled feature tests.", file=sys.stderr)
        return 4 if name == "features" else 1
    if not result.testsRun:
        print("Discovered suite ran no tests.", file=sys.stderr)
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=SUITES)
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    return run_suite(args.suite)


if __name__ == "__main__":
    sys.exit(main())
