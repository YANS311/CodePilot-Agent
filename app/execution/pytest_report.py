"""Interpret verification evidence from the current pytest invocation."""

import xml.etree.ElementTree as ET
from pathlib import Path


def read_pytest_counts(report: Path) -> tuple[int, int] | None:
    try:
        root = ET.parse(report).getroot()
    except (OSError, ET.ParseError):
        return None
    if root.tag != "testsuites":
        return None

    passed = failed = 0
    for case in root.findall("testsuite/testcase"):
        if case.find("failure") is not None or case.find("error") is not None:
            failed += 1
        elif case.find("skipped") is None:
            passed += 1
    return passed, failed


def verification_error(return_code: int, counts: tuple[int, int] | None) -> str:
    if return_code == 0:
        if counts is None:
            return "pytest exited without a valid test report"
        passed, failed = counts
        if passed == 0 or failed:
            return "pytest did not report a passing verification run"
    return ""
