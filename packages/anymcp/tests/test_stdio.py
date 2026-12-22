"""The real protocol: an MCP client starts the server as a child process."""

import json
import os
from pathlib import Path
import sys

import anyio
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


def test_a_client_can_find_describe_run_and_read():
    here = Path(__file__).parent
    path = os.pathsep.join([str(here), str(here.parent / "src"), os.environ.get("PYTHONPATH", "")])
    server = StdioServerParameters(command=sys.executable, args=["-m", "anymcp", "serve", "--domains", "fake",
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
