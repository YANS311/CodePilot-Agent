---
name: result-verification
description: Independently verify an existing coding change or an agent's reported test results by checking the delivered diff, running the agreed acceptance check, and reporting evidence gaps.
---

# Result verification

1. Identify the candidate under review and the acceptance criteria. Inspect the delivered diff, including the test target and any changes to assertions, fixtures, or skip conditions. Keep the candidate unchanged while verifying it.
2. Run the agreed acceptance check yourself against the delivered workspace. For a before-and-after comparison, use the same target, seed or input, settings, and environment. Use the test runner's exit status and counts to distinguish a pass from all-skipped tests, no tests collected, a timeout, or an environment error.
3. If the check fails, run it against the unchanged baseline when feasible. Report whether the same failure also occurs there. Mark a case unverified if its baseline or prerequisite is unavailable.
4. Report the observed diff, commands, exit codes, pass/fail/skip counts, and scope. Keep the agent's own verification attempts separate from the independent final check. Scripted responses and real local tests can validate behavior in those fixtures. Report real-model effectiveness as unverified unless separately measured.
