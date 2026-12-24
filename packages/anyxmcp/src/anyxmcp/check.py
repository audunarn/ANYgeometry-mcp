"""Conformance check of one provider, for use in each package's own tests."""

from __future__ import annotations

import json
import subprocess
import sys

from .contract import check_provider, load_factory
from .host import Host, HostError, dumps
from .paths import Roots

_LAZY = """
import json, sys
from importlib import import_module
module, _, attribute = sys.argv[1].partition(":")
import_module(module.partition(".")[0])
before = set(sys.modules)
provider = getattr(import_module(module), attribute)()
operations = list(provider.operations)
def tops(names):
    return {name.partition(".")[0] for name in names}
eager = sorted(tops(set(sys.modules) - before) & {"numpy", "scipy", "h5py", "xarray"})
# Then use it as the host does.  Only the imports count here: the host reports
# what the calls themselves do wrong.
def no_files(*_arguments, **_options):
    raise ValueError("no files in this check")
try:
    session = provider.open({"resolve_read": no_files, "resolve_write": no_files})
    for item in operations:
        if item["effect"] == "read" and not item["input_schema"].get("required"):
            try:
                session.call(item["name"], {})
            except Exception:
                pass
    session.close()
except Exception:
    pass
print()
print("ANYXMCP-CHECK " + json.dumps({"forbidden": sorted(tops(sys.modules) & {"mcp", "anyxmcp"}), "eager": eager}))
"""


def _imports_host(module: str) -> bool:
    """True if the provider's source imports the host or an MCP library anywhere."""

    import ast
    from importlib.util import find_spec

    spec = find_spec(module)
    if spec is None or not spec.origin or not spec.origin.endswith(".py"):
        return False
    with open(spec.origin, "rb") as stream:
        tree = ast.parse(stream.read())
    names = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    names += [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and not node.level]
    return any(name.partition(".")[0] in ("mcp", "anyxmcp") for name in names)


def check_target(domain: str, target: str) -> list[str]:
    """Return the problems found; an empty list means the provider conforms."""

    problems: list[str] = []
    try:
        provider = check_provider(domain, load_factory(target)())
    except Exception as error:
        return [f"{type(error).__name__}: {error}"]
    lazy = subprocess.run([sys.executable, "-c", _LAZY, target], capture_output=True, text=True, timeout=120)
    if lazy.returncode:
        problems.append(f"fresh import failed: {lazy.stderr.strip()[-500:]}")
    else:
        line = next(item for item in lazy.stdout.splitlines() if item.startswith("ANYXMCP-CHECK "))
        found = json.loads(line.partition(" ")[2])
        if not found["forbidden"] and _imports_host(target.partition(":")[0]):
            problems.append("the provider's source imports mcp or anyxmcp; neither it nor its package may need them")
        if found["forbidden"]:
            problems.append(f"loading or using the provider imports {', '.join(found['forbidden'])}; neither it nor its package may need them")
        # What the package's own __init__ imports is its own choice.
        if found["eager"]:
            problems.append(f"listing operations imports {', '.join(found['eager'])}; import them in open() or call()")
    host = Host({domain: load_factory(target)}, Roots(()))
    try:
        for item in provider.operations.values():
            for name, schema in item.input_schema.get("properties", {}).items():
                if not isinstance(schema, dict) or not (schema.get("description") or "enum" in schema or "const" in schema or schema.get("type") == "boolean"):
                    problems.append(f"{item.full_name}: argument {name!r} has no description")
            if len(dumps(item.input_schema)) > 8_000:
                problems.append(f"{item.full_name}: the argument schema is over 8000 characters")
            try:
                host.call(item.full_name, {"no_such_argument": 1})
                problems.append(f"{item.full_name}: accepted an unknown argument")
            except HostError as error:
                if error.code not in ("BAD_ARGUMENTS", "WRITE_DISABLED"):
                    problems.append(f"{item.full_name}: unknown argument gave {error.code}")
            if item.effect == "read" and not item.input_schema.get("required"):
                try:
                    host.call(item.full_name, {})
                except Exception as error:
                    # A typed refusal is an answer; anything else is a defect.
                    if not isinstance(getattr(error, "code", None), str) or getattr(error, "code") in ("BAD_RESULT", "RESULT_TOO_LARGE"):
                        problems.append(f"{item.full_name}: with no arguments: {type(error).__name__}: {error}")
    finally:
        host.close()
    return problems
