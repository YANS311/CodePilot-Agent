"""Offline regressions for evaluation ownership and test evidence."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.evaluation.runner import EvaluationRunner
from app.evaluation.schema import EvalTask
from app.execution.local_runner import LocalExecutionRunner


@pytest.mark.parametrize(
    ("source", "passed", "failed", "success"),
    [
        ("import pytest\n\ndef test_it():\n    pytest.skip('requires external service')\n", 0, 0, False),
        ("import os\n\ndef test_it():\n    os._exit(0)\n", 0, 0, False),
        ("def test_it():\n    assert True\n", 1, 0, True),
        ("def test_it():\n    assert False, 'not really 99 passed'\n", 0, 1, False),
    ],
    ids=["all-skipped", "premature-zero-exit", "passing-test", "failure-count"],
)
def test_local_pytest_reports_observed_outcomes(tmp_path, source, passed, failed, success):
    (tmp_path / "test_probe.py").write_text(source, encoding="utf-8")
    result = asyncio.run(LocalExecutionRunner().run_pytest(str(tmp_path), "test_probe.py"))
    assert result.success is success, result
    assert (result.passed, result.failed) == (passed, failed), result
    if not passed and not failed:
        assert result.error


def test_eval_cannot_pass_with_only_skipped_tests(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "test_probe.py").write_text(
        "import pytest\n\ndef test_it():\n    pytest.skip('requires external service')\n",
        encoding="utf-8",
    )
    runner = EvaluationRunner(workspace_seed=seed, workspace_eval=tmp_path / "runs",
                              memory_manager=SimpleNamespace(query_task_memory=lambda *a, **kw: []))
    task = EvalTask(id="skip-only", name="skip", task="check", difficulty="easy", category="analysis", test_target="test_probe.py")

    class Agent:
        async def run(self, *_args, **_kwargs):
            return SimpleNamespace(answer="done", tool_calls_count=1)

    result = asyncio.run(runner.run_task(task, lambda *_: Agent()))
    assert not result.test_success
    assert not result.success
    assert result.error == "pytest did not report a passing verification run"


def test_overlapping_attempts_of_same_task_own_separate_workspaces(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "test_probe.py").write_text(
        "from pathlib import Path\n"
        "def test_attempt():\n"
        "    assert Path('attempt.txt').read_text() in {'first', 'second'}\n",
        encoding="utf-8",
    )
    runs = tmp_path / "runs"
    runner = EvaluationRunner(workspace_seed=seed, workspace_eval=runs,
                              memory_manager=SimpleNamespace(query_task_memory=lambda *a, **kw: []))
    task = EvalTask(id="same-id", name="collision", task="check", difficulty="easy", category="analysis", test_target="test_probe.py")
    paths = []

    async def overlap():
        first_started = asyncio.Event()
        finish_first = asyncio.Event()
        first_cleaned = asyncio.Event()
        observed = {}

        class Agent:
            def __init__(self, workspace, label):
                self.workspace = Path(workspace)
                self.label = label
                paths.append(self.workspace)

            async def run(self, *_args, **_kwargs):
                marker = self.workspace / "attempt.txt"
                marker.write_text(self.label, encoding="utf-8")
                if self.label == "first":
                    first_started.set()
                    await finish_first.wait()
                else:
                    finish_first.set()
                    await first_cleaned.wait()
                observed[self.label] = marker.read_text() if marker.exists() else None
                return SimpleNamespace(answer="done", tool_calls_count=1)

        async def first_run():
            try:
                return await runner.run_task(task, lambda root, *_: Agent(root, "first"))
            finally:
                first_cleaned.set()

        first = asyncio.create_task(first_run())
        await asyncio.wait_for(first_started.wait(), timeout=10)
        second = asyncio.create_task(runner.run_task(task, lambda root, *_: Agent(root, "second")))
        results = await asyncio.wait_for(asyncio.gather(first, second), timeout=25)
        return results, observed

    results, observed = asyncio.run(overlap())
    assert len(set(paths)) == 2, (paths, observed)
    assert observed == {"first": "first", "second": "second"}
    assert all(result.success and result.passed == 1 for result in results), results
    assert list(runs.iterdir()) == []
