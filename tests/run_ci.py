"""Run the concurrency gate without using real HTTP or account credentials."""

import sys
import unittest
from pathlib import Path
from unittest import mock

import requests


PATTERNS = (
    "test_scheduled_contention.py",
    "test_concurrent_sprint.py",
    "test_fast_sprint.py",
    "test_scheduled_provenance.py",
    "test_transfer.py",
)


def main():
    """Fail the gate if any test falls through to the real HTTP transport."""
    tests = Path(__file__).resolve().parent
    suite = unittest.TestSuite()
    for pattern in PATTERNS:
        cases = unittest.defaultTestLoader.discover(str(tests), pattern=pattern)
        if not cases.countTestCases():
            raise RuntimeError(f"No regression tests found for {pattern}")
        suite.addTests(cases)

    with mock.patch.object(
        requests.Session, "send", side_effect=AssertionError("CI used real HTTP")
    ) as transport:
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    if transport.called:
        print(f"CI blocked {transport.call_count} real HTTP attempt(s).", file=sys.stderr)
    return int(not result.wasSuccessful() or transport.called)


if __name__ == "__main__":
    sys.exit(main())
