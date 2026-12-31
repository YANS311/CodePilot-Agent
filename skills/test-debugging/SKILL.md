---
name: test-debugging
description: Reproduce failing or flaky tests, fix their cause, and verify the same behavior after the change.
metadata:
  version: "1.1.0"
  tags: "testing, debugging, pytest, failure-isolation"
---

# Test debugging

1. Reproduce the failure with the narrowest relevant test target. Save the command, exit status, and failing assertion or traceback. For flaky behavior, keep the conditions and retry count visible.
2. Separate test collection and environment failures from behavior failures. When an existing change is under review, compare the same target in an unchanged checkout under the same environment. Preserve any user changes.
3. Identify the intended observable behavior. Fix the implementation when it violates that behavior. Change the test or fixture only when its expectation or setup is wrong. Keep the original regression assertion unless the contract itself changes.
4. Rerun the same target after the edit. Expand to a nearby suite when the changed code is shared. Bound retries and report a remaining failure with its evidence when the available budget or evidence is exhausted.
5. Record the baseline result, the diff, and the after-change result. If a fixture or assertion changed, explain which observation establishes the intended behavior.

For Python pytest, a focused target looks like `tests/test_file.py::test_name`. See the [pytest notes](references/pytest_common_pitfalls.md) when collection, imports, or fixture setup fail.
