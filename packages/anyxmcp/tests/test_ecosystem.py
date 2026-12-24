"""The installed ANY* packages together, over the real protocol."""

import json
import os
from pathlib import Path
import sys

import anyio
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
import pytest

DOMAINS = {
    "fem": "anyfem.automation.provider", "geometry": "anygeometry.mcp_provider", "mesh": "anymesher.mcp_provider",
    "solver": "anyfesolver.mcp_provider", "results": "anypostfe.mcp_provider", "files": "anyfileio.mcp_provider",
    "material": "anymaterial.mcp_provider", "section": "anysection.mcp_provider", "loads": "anyloads.mcp_provider",
    "fatigue": "anyfatigue.mcp_provider", "hydro": "anyhydro.mcp_provider", "stability": "anystability.mcp_provider",
}


def command(name, label=None, /, **arguments):
    return {"command": name, "arguments": arguments, **({"name": label} if label else {})}


PLATE = [
    command("AddPoint", "a", x=0, y=0, z=0), command("AddPoint", "b", x=1, y=0, z=0),
    command("AddPoint", "c", x=1, y=1, z=0), command("AddPoint", "d", x=0, y=1, z=0),
    command("AddPlate", "p", vertex_ids=["$a", "$b", "$c", "$d"]),
    command("AddMaterial", name="steel", elastic_modulus=2.1e11, poisson_ratio=0.3, density=7850.0),
    command("AddPlateSection", name="deck", thickness=0.01, material="steel"),
    command("AssignPlate", face_id="$p", section="deck"),
    *(command("AddSupport", ref=f"edge:{n}", constraints=dict.fromkeys(("ux", "uy", "uz", "rx", "ry", "rz"), 0))
      for n in (1, 2, 3, 4)),
    command("AddPressure", ref="$p", value=1000.0, case="sea"),
]


def with_client(tmp_path, body, *more, domains=DOMAINS):
    path = os.pathsep.join([str(Path(__file__).parent.parent / "src"), os.environ.get("PYTHONPATH", "")])
    providers = [part for name, module in domains.items() for part in ("--provider", f"{name}={module}:provider")]
    server = StdioServerParameters(
        command=sys.executable, env={**os.environ, "PYTHONPATH": path},
        args=["-m", "anyxmcp", "serve", "--root", str(tmp_path), "--allow-write", "--domains", ",".join(domains),
              *providers, *more])

    async def run():
        with anyio.fail_after(300):
            async with stdio_client(server) as (read, write), ClientSession(read, write) as client:
                await client.initialize()

                async def call(name, **arguments):
                    made = await client.call_tool(name, arguments)
                    return made.is_error, json.loads(made.content[0].text)

                await body(client, call)

    anyio.run(run)


def test_a_client_models_meshes_solves_and_reads_a_plate(tmp_path):
    pytest.importorskip("anyfem.automation.provider")
    from anyfem.io import load_project
    from anyfem.solve import solve_linear_static

    seen = {}

    async def body(client, call):
        async def fem(tool, operation, **arguments):
            failed, made = await call(tool, operation=f"fem.{operation}", arguments=arguments)
            assert not failed, made
            return made

        await fem("any_run", "run_commands", commands=PLATE)
        await fem("any_run", "mesh", target_size=0.1)
        await fem("any_run", "solve", analysis="linear_static", load_case="sea")
        seen.update(await fem("any_read", "result_summary"))
        await fem("any_run", "save_project", path="plate.anyfem")

    with_client(tmp_path, body, domains={"fem": DOMAINS["fem"]})
    project = load_project(tmp_path / "plate.anyfem")
    direct = solve_linear_static(project, target_size=0.1, load_case="sea")
    assert seen["max_translation"]["value_m"] == pytest.approx(direct.max_translation()[1], rel=1e-9)
    # Clamped square plate: w = 0.00126 q a^4 / D (Timoshenko).
    stiffness = 2.1e11 * 0.01**3 / (12 * (1 - 0.3**2))
    assert seen["max_translation"]["value_m"] == pytest.approx(0.00126 * 1000.0 / stiffness, rel=0.05)


def test_every_domain_is_served_by_one_small_tool_list(tmp_path):
    for module in DOMAINS.values():
        pytest.importorskip(module)

    async def body(client, call):
        tools = (await client.list_tools()).tools
        text = json.dumps([tool.model_dump(mode="json", exclude_none=True) for tool in tools], separators=(",", ":"))
        assert len(tools) == 4 and len(text) / 4 < 1500
        failed, found = await call("any_find")
        assert not failed and {row["domain"] for row in found["domains"]} == set(DOMAINS)
        assert not [row for row in found["domains"] if "unavailable" in row]
        failed, curves = await call("any_read", operation="fatigue.curves", arguments={"environment": "air"})
        assert not failed and curves
        failed, value = await call("any_read", operation="loads.evaluate_expression", arguments={
            "expression": "rho*g*max(0, -z)", "points": [[0, 0, -2]], "parameters": {"rho": 1025}})
        assert not failed and value["values"] == [1025 * 9.80665 * 2]

    with_client(tmp_path, body)


def test_a_broken_package_does_not_stop_the_others(tmp_path):
    pytest.importorskip("anyloads.mcp_provider")

    async def body(client, call):
        failed, found = await call("any_find")
        assert not failed and {row["domain"]: "unavailable" in row for row in found["domains"]} == {"loads": False, "broken": True}
        failed, _value = await call("any_read", operation="loads.check_expression", arguments={"expression": "x+1"})
        assert not failed

    with_client(tmp_path, body, domains={"loads": DOMAINS["loads"], "broken": "no_such_package_here"})
