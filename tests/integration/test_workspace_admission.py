"""Loopback HTTP/SSE tests for the workspace admission contract."""

from __future__ import annotations

import asyncio
import socket
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn

from app.agent.react_agent import AgentRunResult
from app.api import chat as chat_api
from app.core.workspace_lock import WorkspaceLockManager
from app.main import app
from app.models.tool import ToolCall
from app.tools.registry import ToolRegistry
from app.tools.write_file import WriteFileTool


@pytest.fixture
def controlled_workspace(tmp_path, monkeypatch):
    (tmp_path / "uploads" / "other").mkdir(parents=True)
    entered = asyncio.Event()
    release = asyncio.Event()
    cancelled = asyncio.Event()
    calls = Counter()
    monkeypatch.setattr(chat_api.settings, "workspace_root", tmp_path)
    manager = WorkspaceLockManager()
    monkeypatch.setattr(chat_api, "get_lock_manager", lambda: manager)

    registry = ToolRegistry()
    registry.register(WriteFileTool())

    class Agent:
        def __init__(self, workspace_root):
            self.workspace = Path(workspace_root)

        async def run(self, task):
            calls[task] += 1
            if task == "hold":
                entered.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            if task == "fail":
                raise RuntimeError("offline execution failed")
            path = self.workspace / "effects.txt"
            content = path.read_text(encoding="utf-8") if path.exists() else ""
            result = await registry.execute(
                ToolCall(id=task, name="write_file", arguments={"path": path.name, "content": content + task + "\n"}),
                str(self.workspace),
            )
            assert result.success, result.output
            return AgentRunResult(answer=task, tool_calls_count=1, tool_results=[result])

    monkeypatch.setattr(chat_api, "_build_agent", Agent)
    return tmp_path, entered, release, cancelled, calls


@asynccontextmanager
async def loopback():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        running = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if running.done():
                        await running
                        raise RuntimeError("loopback server did not start")
                    await asyncio.sleep(0)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5) as client:
                yield client
        finally:
            server.should_exit = True
            await asyncio.wait_for(running, timeout=8)


@pytest.mark.parametrize("first_route", ["chat", "chat/stream"])
def test_overlapping_requests_reject_same_workspace_but_run_on_other_workspace(
    controlled_workspace, first_route,
):
    root, entered, release, _, calls = controlled_workspace

    async def scenario():
        async with loopback() as client:
            first = asyncio.create_task(client.post(f"/api/{first_route}", json={"task": "hold"}))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                ordinary, stream, other = await asyncio.gather(
                    client.post("/api/chat", json={"task": "ordinary"}),
                    client.post("/api/chat/stream", json={"task": "stream"}),
                    client.post("/api/chat", json={"task": "other", "workspace_id": "other"}),
                )
                status = (await client.get("/api/lock/status")).json()
                effects_while_held = (root / "effects.txt").exists()
            finally:
                release.set()
                original = await first
            assert original.status_code == 200
            assert ordinary.status_code == 409, ordinary.text
            assert ordinary.json()["detail"] == "Workspace is busy; retry after the current task completes."
            assert stream.status_code == 200
            assert "event: error" in stream.text and '"code": "workspace_busy"' in stream.text
            assert "event: final" not in stream.text
            assert other.status_code == 200 and other.json()["answer"] == "other"
            assert status["status"] == "locked" and status["queue_length"] == 0
            assert not effects_while_held
            retry = await client.post("/api/chat", json={"task": "ordinary"})
            assert retry.status_code == 200
            assert calls == {"hold": 1, "other": 1, "ordinary": 1}
            assert (root / "effects.txt").read_text().splitlines() == ["hold", "ordinary"]
            assert (root / "uploads" / "other" / "effects.txt").read_text().splitlines() == ["other"]

    asyncio.run(scenario())


def test_stream_disconnect_and_execution_errors_release_workspace(controlled_workspace):
    root, entered, release, cancelled, calls = controlled_workspace

    async def scenario():
        async with loopback() as client:
            try:
                async with client.stream("POST", "/api/chat/stream", json={"task": "hold"}) as response:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    assert response.status_code == 200
                await asyncio.wait_for(cancelled.wait(), timeout=5)
            finally:
                release.set()
            assert (await client.get("/api/lock/status")).json()["status"] == "unlocked"
            failed_http = await client.post("/api/chat", json={"task": "fail"})
            assert failed_http.status_code == 500
            failed_sse = await client.post("/api/chat/stream", json={"task": "fail"})
            assert failed_sse.status_code == 200 and "event: error" in failed_sse.text
            assert "event: final" not in failed_sse.text
            again = await client.post("/api/chat", json={"task": "again"})
            assert again.status_code == 200
            assert calls == {"hold": 1, "fail": 2, "again": 1}
            assert (root / "effects.txt").read_text().splitlines() == ["again"]

    asyncio.run(scenario())
