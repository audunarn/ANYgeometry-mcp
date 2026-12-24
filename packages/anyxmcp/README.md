# anyxmcp

One MCP server for the ANY* engineering packages. Any MCP client, and so any LLM that a
client can drive, can build, mesh, solve and read an ANYfem model, and use the packages
around it.

`anyxmcp` holds no engineering code. Each package describes its own operations in plain
Python data and registers them under the entry point group `anyxmcp.providers`. The server
finds the installed ones. A package that is missing or broken does not stop the others.

| Domain | Package | What it offers |
| --- | --- | --- |
| `fem` | ANYfem | Projects, modelling commands, checks, meshing, solving, results, save, report |
| `geometry` | ANYgeometry | Models, queries, intersections, validation |
| `mesh` | ANYmesher | Meshing a geometry file and mesh quality |
| `solver` | ANYfeSolver | Element formulations, analysis capabilities, runtimes |
| `results` | ANYpostFE | Results files, extremes, probes |
| `files` | ANYfileIO | Reading model and results files |
| `material` | ANYmaterial | Steel grades, hardening curves, material library |
| `section` | ANYsection | Beam-section catalogue |
| `loads` | ANYloads | Pressure formulas and tables, waves, Morison force |
| `fatigue` | ANYfatigue | S-N curves, Miner and Weibull damage |
| `hydro` | ANYhydro | Hydrodynamic coefficient sets |
| `stability` | ANYstability | Hydrostatics and equilibrium |

## Install and check

Install `anyxmcp` in the Python environment that has the packages:

```
python -m pip install ./packages/anyxmcp
anyxmcp list
anyxmcp check
```

The project `anymcp` on PyPI is unrelated to this server.

`list` shows the domains found. `check` tests every provider against the contract below and
returns a non-zero exit code on a fault.

## Connect a client

The server speaks MCP over standard input and output. Most clients take this form:

```json
{
  "mcpServers": {
    "any": {
      "command": "C:/path/to/environment/Scripts/python.exe",
      "args": ["-m", "anyxmcp", "serve", "--root", "C:/path/to/work", "--allow-write"]
    }
  }
}
```

| Option | Meaning |
| --- | --- |
| `--root DIR` | Files can be read only under this folder. Repeat for more folders. |
| `--allow-write` | Files can also be written under the roots. Without it, saving is refused. |
| `--domains a,b` | Offer only these domains. |
| `--tools compact` | Default: four tools for everything, see below. |
| `--tools direct` | One typed tool per operation, named `domain__operation`. |
| `--max-result-bytes N` | Largest result; a larger one is refused with advice to page. At least 1000. |
| `--provider DOMAIN=module:callable` | Add a provider that is not installed as an entry point. |

## Four tools

The tool list costs an LLM context on every turn, so the default is four tools with about
540 tokens of text in total, however many packages are installed:

| Tool | Use |
| --- | --- |
| `any_find` | Search domains and operations |
| `any_describe` | A domain's guide, or the exact input schema of operations |
| `any_read` | Run an operation that changes nothing |
| `any_run` | Run an operation that edits a model, computes or writes a file |

Use `--tools direct` for a client that works better with one typed tool per operation, and
combine it with `--domains` to keep the list short.

A refusal is returned as an error result with a stable `code`, a message and, where known,
the `path` of the argument at fault. Results are compact JSON.

## Write a provider

A provider and its package import neither `anyxmcp` nor an MCP or LLM package:

```python
class Provider:
    contract = 1
    domain = "example"
    version = "1.0"
    summary = "One line for any_find"
    guide = "Units, order of work and limits, at most 1500 characters."
    operations = (
        {
            "name": "double",
            "effect": "read",            # read, edit, compute or write
            "summary": "Twice a number",
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"value": {"type": "number", "description": "any number"}},
                "required": ["value"],
            },
        },
    )

    def open(self, context):
        return Session(context)


class Session:
    def __init__(self, context):
        self.context = context

    def call(self, name, arguments):
        return {"value": 2 * arguments["value"]}

    def close(self):
        pass


def provider():
    return Provider()
```

```toml
[project.entry-points."anyxmcp.providers"]
example = "example.mcp_provider:provider"
```

- Files go through `context["resolve_read"](path)` and
  `context["resolve_write"](path, overwrite=False)`. They apply the roots and
  `--allow-write`.
- Raise an exception with `code`, and optionally `path` and `details`, for a refusal.
- Import numerical packages inside the operation that needs them, so listing stays fast.
- An operation with effect `edit`, `compute` or `write` either raises and leaves the state as
  it was, or returns. If its reply is too large, the server says that the operation was done.
- A schema type `integer` accepts `2`, not `2.0`.
- Run `anyxmcp check --provider example=example.mcp_provider:provider`.

## Limits

- One server process holds one open session per domain. It does not connect to a running
  ANYfem window; exchange a project with the application through a saved file.
- Domains do not share objects. Geometry made in `geometry` reaches `mesh` through a file,
  which needs `--allow-write`. ANYfem's own domain needs neither.
- Besides the roots, a package may read its own data and files that the user configured for
  it, such as the user material library. The caller cannot choose those.
- The path check protects against mistakes by a model. It is not a sandbox for hostile
  code running as the same user, or against files that another program replaces during a call.
- Paths are full, or relative to a root, and contain no `..`.
- The calls of one domain run in the order they arrive; only a read may pass a save that waits.
  Saves run in the order they arrive in the whole server.
- Cancelling a call stops it only while it waits. ANYfem's long work runs as jobs, which
  `fem.cancel_job` stops.
