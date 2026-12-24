"""The real protocol: an MCP client starts the server as a child process."""

import json
import os
from pathlib import Path
import sys
from functools import partial

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


def test_a_client_can_find_describe_run_and_read():
    here = Path(__file__).parent
    path = os.pathsep.join([str(here), str(here.parent / "src"), os.environ.get("PYTHONPATH", "")])
    server = StdioServerParameters(command=sys.executable, args=["-m", "anyxmcp", "serve", "--domains", "fake",
                                   "--provider", "fake=fake_provider:provider"], env={**os.environ, "PYTHONPATH": path})

    async def run():
        with anyio.fail_after(60):
            async with stdio_client(server) as (read, write), ClientSession(read, write) as client:
                started = await client.initialize()
                assert "any_find" in started.instructions
                assert [tool.name for tool in (await client.list_tools()).tools] == ["any_find", "any_describe", "any_read", "any_run"]

                async def call(name, **arguments):
                    made = await client.call_tool(name, arguments)
                    return made.is_error, json.loads(made.content[0].text)

                assert (await call("any_find"))[1]["domains"][0]["domain"] == "fake"
                assert (await call("any_describe", names=["fake.set_value"]))[1]["fake.set_value"]["effect"] == "edit"
                assert await call("any_run", operation="fake.noisy") == (False, {"done": True})
                assert await call("any_run", operation="fake.set_value", arguments={"value": 4}) == (False, {"value_m": 4})
                assert await call("any_read", operation="fake.state") == (False, {"value_m": 4})
                failed, body = await call("any_read", operation="fake.set_value", arguments={"value": 5})
                assert failed and body["error"]["code"] == "WRONG_TOOL"

    anyio.run(run)


def _server(target, *more):
    here = Path(__file__).parent
    path = os.pathsep.join([str(here), str(here.parent / "src"), os.environ.get("PYTHONPATH", "")])
    return StdioServerParameters(command=sys.executable, env={**os.environ, "PYTHONPATH": path},
                                 args=["-m", "anyxmcp", "serve", "--domains", "fake", "--provider", f"fake=fake_provider:{target}", *more])


def test_a_cancelled_call_that_still_waits_never_runs():
    async def run():
        with anyio.fail_after(60):
            async with stdio_client(_server("provider")) as (read, write), ClientSession(read, write) as client:
                await client.initialize()

                async def call(name, operation, **arguments):
                    made = await client.call_tool(name, {"operation": operation, "arguments": arguments})
                    return json.loads(made.content[0].text)

                async with anyio.create_task_group() as group:
                    group.start_soon(call, "any_run", "fake.wait")
                    await anyio.sleep(1)
                    with anyio.move_on_after(0.5) as scope:
                        await call("any_run", "fake.set_value", value=17)
                    assert scope.cancelled_caught
                assert await call("any_read", "fake.state") == {"value_m": 0.0}

    anyio.run(run)


def test_printing_while_loading_or_closing_stays_out_of_the_protocol():
    import subprocess

    for mode in ("compact", "direct"):
        server = _server("chatty", "--tools", mode)
        first = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params":
                {"name": "fake__state", "arguments": {}} if mode == "direct" else {"name": "any_read", "arguments": {"operation": "fake.state"}}}
        child = subprocess.Popen([server.command, *server.args], env=server.env, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for message in (first, {"jsonrpc": "2.0", "method": "notifications/initialized"}, call):
                child.stdin.write(json.dumps(message) + "\n")
                child.stdin.flush()
                if "id" in message:
                    assert json.loads(child.stdout.readline())["id"] == message["id"]
            out, err = child.communicate(timeout=30)
        finally:
            child.kill()
        assert out == "" and "factory banner" in err and "closing banner" in err and "native closing banner" in err, mode


def test_a_cancelled_write_that_waits_for_another_domain_never_runs(tmp_path):
    base = _server("provider", "--root", str(tmp_path), "--allow-write")
    base.args[base.args.index("fake")] = "fake,other"
    base.args += ["--provider", "other=fake_provider:other"]

    async def run():
        with anyio.fail_after(60):
            async with stdio_client(base) as (read, write), ClientSession(read, write) as client:
                await client.initialize()

                async def save(operation, path):
                    return await client.call_tool("any_run", {"operation": operation, "arguments": {"path": path}})

                await client.call_tool("any_read", {"operation": "other.state"})
                async with anyio.create_task_group() as group:
                    group.start_soon(save, "fake.very_slow_save", "first.txt")
                    await anyio.sleep(1)
                    with anyio.move_on_after(0.5) as scope:
                        await save("other.save", "second.txt")
                    assert scope.cancelled_caught
                await client.call_tool("any_read", {"operation": "other.state"})

    anyio.run(run)
    assert (tmp_path / "first.txt").exists() and not (tmp_path / "second.txt").exists()


def test_many_descriptions_of_a_slow_domain_do_not_stop_a_loaded_one():
    base = _server("provider")
    base.args[base.args.index("fake")] = "fake,slow"
    base.args += ["--provider", "slow=fake_provider:slow_to_load"]

    async def run():
        with anyio.fail_after(60):
            async with stdio_client(base) as (read, write), ClientSession(read, write) as client:
                await client.initialize()
                await client.call_tool("any_read", {"operation": "fake.state"})
                async with anyio.create_task_group() as group:
                    for _ in range(20):
                        group.start_soon(client.call_tool, "any_describe", {"names": ["slow"]})
                    await anyio.sleep(0.5)
                    with anyio.fail_after(3):
                        await client.call_tool("any_read", {"operation": "fake.state"})

    anyio.run(run)


def test_a_write_that_waits_for_another_domain_does_not_block_reads(tmp_path):
    base = _server("provider", "--root", str(tmp_path), "--allow-write")
    base.args[base.args.index("fake")] = "fake,other"
    base.args += ["--provider", "other=fake_provider:other"]

    async def run():
        with anyio.fail_after(60):
            async with stdio_client(base) as (read, write), ClientSession(read, write) as client:
                await client.initialize()

                async def save(operation, path):
                    await client.call_tool("any_run", {"operation": operation, "arguments": {"path": path}})

                async with anyio.create_task_group() as group:
                    group.start_soon(save, "fake.very_slow_save", "first.txt")
                    await anyio.sleep(1)
                    group.start_soon(save, "other.save", "second.txt")
                    await anyio.sleep(0.3)
                    with anyio.fail_after(2):
                        await client.call_tool("any_read", {"operation": "other.state"})

    anyio.run(run)
    assert (tmp_path / "first.txt").exists() and (tmp_path / "second.txt").exists()


@pytest.mark.parametrize("domain, factory, loaded", [("other", "other", True), ("slow", "slow_to_load", False)])
def test_a_save_holds_the_state_at_the_time_it_was_sent(tmp_path, domain, factory, loaded):
    base = _server("provider", "--root", str(tmp_path), "--allow-write")
    base.args[base.args.index("fake")] = f"fake,{domain}"
    base.args += ["--provider", f"{domain}=fake_provider:{factory}"]

    async def run():
        with anyio.fail_after(60):
            async with stdio_client(base) as (read, write), ClientSession(read, write) as client:
                await client.initialize()

                async def call(operation, **arguments):
                    await client.call_tool("any_run", {"operation": operation, "arguments": arguments})

                if loaded:
                    await call(f"{domain}.set_value", value=10)
                async with anyio.create_task_group() as group:
                    group.start_soon(partial(call, "fake.very_slow_save", path="first.txt"))
                    await anyio.sleep(0.5)
                    if not loaded:
                        group.start_soon(partial(call, f"{domain}.set_value", value=10))
                    group.start_soon(partial(call, f"{domain}.save", path="second.txt"))
                    group.start_soon(partial(call, f"{domain}.set_value", value=20))

    anyio.run(run)
    assert float((tmp_path / "second.txt").read_text()) == 10
