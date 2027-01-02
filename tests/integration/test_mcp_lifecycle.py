"""Exercise MCP ownership through FastAPI and real stdio child processes."""

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from app.api import tools
from app.main import app
from app.mcp.client import StdioTransport
from app.mcp.registry import MCPRegistry


SERVER = """
import json
import os
from pathlib import Path
import sys

root, label = Path(sys.argv[1]), sys.argv[2]
held = []
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    request_id = message["id"]
    method = message["method"]
    action = message.get("params", {}).get("arguments", {}).get("action")
    if method == "tools/call" and action == "hold":
        held.append(request_id)
        if label == "buffered":
            # Exercise process exit with enough stderr to pause the reader.
            (root / (label + "-received")).touch()
            while True:
                os.write(2, b"diagnostic" * 4096)
        (root / (label + "-received")).touch()
        continue
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "serverInfo": {"name": label}, "capabilities": {}}
    elif method == "tools/list":
        result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
    else:
        result = {"content": [{"type": "text", "text": label}]}
        if action == "release":
            for pending_id in held:
                print(json.dumps({"jsonrpc": "2.0", "id": pending_id, "result": result}), flush=True)
            held.clear()
    print(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}), flush=True)
"""


@pytest.fixture
def environment(tmp_path, monkeypatch):
    registry = MCPRegistry()
    monkeypatch.setattr(tools, "mcp_registry", registry)
    script = tmp_path / "stdio_server.py"
    script.write_text(SERVER, encoding="utf-8")
    started = []
    real_start = StdioTransport.start

    async def record_start(transport):
        await real_start(transport)
        started.append(transport)

    monkeypatch.setattr(StdioTransport, "start", record_start)

    @asynccontextmanager
    async def harness():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as api:
            try:
                yield api
            finally:
                for transport in started:
                    await StdioTransport.close(transport)

    def config(label, name="fixture"):
        return {"name": name, "transport": "stdio", "command": sys.executable,
                "args": [str(script), str(tmp_path), label], "namespace_tools": True}

    async def received(label):
        async with asyncio.timeout(5):
            while not (tmp_path / f"{label}-received").exists():
                await asyncio.sleep(.01)

    return registry, harness, config, received


@pytest.mark.parametrize("label", ["delete", "buffered"])
def test_delete_reaps_process_and_settles_pending(environment, label):
    registry, harness, config, received = environment

    async def scenario():
        async with harness() as api:
            assert (await api.post("/api/mcp/connect", json=config(label))).status_code == 200
            client = registry.get_client("fixture")
            transport = client.transport
            process = transport._process
            reader = transport._reader_task
            pending = asyncio.create_task(client.call_tool("echo", {"action": "hold"}))
            try:
                await received(label)
                if label == "buffered":
                    async with asyncio.timeout(5):
                        while len(process.stderr._buffer) < 131072:
                            await asyncio.sleep(.01)
                assert (await api.delete("/api/mcp/servers/fixture")).status_code == 200
                assert process.returncode is not None
                assert reader.done()
                with pytest.raises(RuntimeError, match="MCP stdio process closed"):
                    await asyncio.wait_for(pending, 2)
                assert registry.get_client("fixture") is None
                assert not registry.list_tools()
                assert (await api.delete("/api/mcp/servers/fixture")).status_code == 404
                await asyncio.gather(transport.close(), transport.close())
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(scenario())


def test_cancelled_request_releases_pending_before_late_reply(environment):
    registry, harness, config, received = environment

    async def scenario():
        async with harness() as api:
            assert (await api.post("/api/mcp/connect", json=config("cancel"))).status_code == 200
            client = registry.get_client("fixture")
            transport = client.transport
            pending = asyncio.create_task(client.call_tool("echo", {"action": "hold"}))
            try:
                await received("cancel")
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                assert not transport._pending_requests
                assert await client.call_tool("echo", {"action": "release"}) == "cancel"
                assert await client.call_tool("echo") == "cancel"
                assert not transport._pending_requests
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(scenario())


def test_same_name_transition_owns_old_process_and_other_server_can_connect(environment, monkeypatch):
    registry, harness, config, received = environment

    async def scenario():
        async with harness() as api:
            assert (await api.post("/api/mcp/connect", json=config("old"))).status_code == 200
            old = registry.get_client("fixture")
            transport = old.transport
            old_process = transport._process
            old_reader = transport._reader_task
            close_started = asyncio.Event()
            finish_close = asyncio.Event()
            real_close = transport.close

            async def gated_close():
                close_started.set()
                await finish_close.wait()
                await real_close()

            monkeypatch.setattr(transport, "close", gated_close)
            pending = asyncio.create_task(old.call_tool("echo", {"action": "hold"}))
            replacement = None
            final = None
            try:
                await received("old")
                replacement = asyncio.create_task(api.post("/api/mcp/connect", json=config("next")))
                await asyncio.wait_for(close_started.wait(), 3)
                assert registry.get_client("fixture") is old
                other = await asyncio.wait_for(api.post("/api/mcp/connect", json=config("parallel", "other")), 3)
                assert other.status_code == 200
                assert await registry.get_client("other").call_tool("echo") == "parallel"
                # Return an old reply during the handoff, while the old transport still owns it.
                assert await old.call_tool("echo", {"action": "release"}) == "old"
                assert await pending == "old"

                final = asyncio.create_task(api.post("/api/mcp/connect", json=config("last")))
                finish_close.set()
                assert (await asyncio.wait_for(replacement, 5)).status_code == 200
                assert (await asyncio.wait_for(final, 5)).status_code == 200
                successor = registry.get_client("fixture")
                assert successor is not old
                assert old_process.returncode is not None and old_reader.done()
                assert await successor.call_tool("echo") == "last"
                assert registry.get_tool("mcp_fixture_echo").client is successor
                with pytest.raises(RuntimeError):
                    await old.call_tool("echo")
            finally:
                finish_close.set()
                tasks = [t for t in (pending, replacement, final) if t is not None]
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["delete", "replace"])
def test_close_failure_keeps_registered_owner_for_retry(environment, monkeypatch, operation):
    registry, harness, config, _ = environment

    async def scenario():
        async with harness() as api:
            assert (await api.post("/api/mcp/connect", json=config("retry"))).status_code == 200
            original = registry.get_client("fixture")
            transport = original.transport
            process = transport._process
            real_close = transport.close
            attempts = 0

            async def fail_once():
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise OSError("test close failure")
                await real_close()

            monkeypatch.setattr(transport, "close", fail_once)
            if operation == "delete":
                failed = await api.delete("/api/mcp/servers/fixture")
            else:
                failed = await api.post("/api/mcp/connect", json=config("replaced"))
            assert failed.is_error
            assert attempts == 1
            assert registry.get_client("fixture") is original
            assert process.returncode is None
            if operation == "delete":
                retried = await api.delete("/api/mcp/servers/fixture")
                assert registry.get_client("fixture") is None
            else:
                retried = await api.post("/api/mcp/connect", json=config("replaced"))
                assert await registry.get_client("fixture").call_tool("echo") == "replaced"
            assert retried.status_code == 200 and attempts == 2
            assert process.returncode is not None

    asyncio.run(scenario())
