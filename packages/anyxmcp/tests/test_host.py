import json
import os
from pathlib import Path
import sys
import threading

import pytest

import fake_provider
from anyxmcp.check import check_target
from anyxmcp.contract import ContractError, check_provider, discover
from anyxmcp.host import Host, HostError
from anyxmcp.paths import PathRefused, Roots
from anyxmcp.server import COMPACT_TOOLS, INSTRUCTIONS, Tools


def make(tmp_path=None, write=False, **options):
    roots = Roots((tmp_path,) if tmp_path else (), allow_write=write)
    return Host({"fake": fake_provider.provider, "gone": fake_provider.broken}, roots, **options)


def refused(call, *args, **kwargs):
    with pytest.raises(ValueError) as caught:
        call(*args, **kwargs)
    return caught.value


def test_a_broken_provider_is_named_and_does_not_stop_the_others():
    host = make()
    listed = {item["domain"]: item for item in host.find()["domains"]}
    assert "no module named numerics" in listed["gone"]["unavailable"]
    assert listed["fake"]["operations"] == len(fake_provider.Provider.operations)
    found = host.find("set value")
    assert found["operations"][0]["name"] == "fake.set_value"
    assert "gone" in found["unavailable"][0]
    assert refused(host.call, "gone.x").code == "DOMAIN_UNAVAILABLE"


def test_describe_gives_guide_and_schema():
    made = make().describe(["fake", "fake.set_value", "fake.save"])
    assert "Units: m" in made["fake"]["guide"] and len(made["fake"]["operations"]) == len(fake_provider.Provider.operations)
    assert made["fake.set_value"]["arguments"]["required"] == ["value"]
    assert made["fake.save"]["disabled"]


def test_state_is_kept_between_calls():
    host = make()
    host.call("fake.set_value", {"value": 2.5}, reading=False)
    assert host.call("fake.state", reading=True) == {"value_m": 2.5}
    session = host._sessions["fake"]
    host.close()
    assert session.closed


@pytest.mark.parametrize("arguments", [{"value": True}, {"value": "2"}, {}, {"value": 1, "extra": 1}, {"value": float("nan")}, []])
def test_bad_arguments_are_refused_before_the_provider(arguments):
    host = make()
    assert refused(host.call, "fake.set_value", arguments).code == "BAD_ARGUMENTS"
    assert not host._sessions


def test_the_read_tool_cannot_change_anything():
    host = make()
    assert refused(host.call, "fake.set_value", {"value": 1.0}, reading=True).code == "WRONG_TOOL"
    assert refused(host.call, "fake.state", {}, reading=False).code == "WRONG_TOOL"


def test_unknown_operation_suggests_a_name():
    assert refused(make().call, "fake.setvalue").details["similar"][0] == "fake.set_value"


def test_a_too_large_result_of_a_read_is_refused():
    host = make(max_result_bytes=1000)
    assert refused(host.call, "fake.long_text").code == "RESULT_TOO_LARGE"


def test_error_kinds():
    tools = Tools(make())

    def error(kind):
        import json

        made = tools.call("any_read", {"operation": "fake.fail", "arguments": {"kind": kind}})
        assert made.is_error
        return json.loads(made.content[0].text)["error"]

    assert error("typed") == {"code": "NO_SUCH_THING", "message": "nothing called b", "path": "$.name", "details": {"known": ["a"]}}
    assert error("value") == {"code": "REFUSED", "message": "ValueError: thickness must be positive"}
    assert error("nan")["code"] == "BAD_RESULT"
    assert error("other")["code"] == "INTERNAL"


def test_files_only_inside_the_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("inside")
    (tmp_path / "b.txt").write_text("outside")
    host = make(root)
    assert host.call("fake.read_text", {"path": "a.txt"}) == {"text": "inside"}
    assert host.call("fake.read_text", {"path": str(root / "a.txt")}) == {"text": "inside"}
    for path in ("../b.txt", str(tmp_path / "b.txt"), "x/../../b.txt", "//server/share/a.txt", r"\\server\share\a.txt"):
        assert refused(host.call, "fake.read_text", {"path": path}).code in ("OUTSIDE_ROOT", "NOT_FOUND"), path
    assert refused(host.call, "fake.read_text", {"path": "none.txt"}).code == "NOT_FOUND"
    assert refused(make().call, "fake.read_text", {"path": "a.txt"}).code == "NO_ROOT"


@pytest.mark.skipif(os.name != "nt", reason="Windows path forms")
def test_windows_outside_paths_are_refused_without_touching_them(tmp_path, monkeypatch):
    roots = Roots((tmp_path,))
    monkeypatch.setattr(Path, "resolve", lambda *a, **k: pytest.fail("an outside path was accessed"))
    for path in (r"\\server\share\a.txt", "//server/share/a.txt", r"C:\Windows\win.ini", r"\\?\C:\Windows\win.ini"):
        assert refused(roots.resolve_read, path).code == "OUTSIDE_ROOT"


def test_a_link_out_of_the_root_is_refused(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "b.txt").write_text("outside")
    try:
        (root / "link.txt").symlink_to(tmp_path / "b.txt")
    except OSError:
        pytest.skip("this account may not create links")
    assert refused(Roots((root,)).resolve_read, "link.txt").code == "OUTSIDE_ROOT"


def test_writing_needs_permission_and_never_replaces_silently(tmp_path):
    assert refused(make(tmp_path).call, "fake.save", {"path": "a.txt"}).code == "WRITE_DISABLED"
    assert refused(Roots((tmp_path,)).resolve_write, "a.txt").code == "WRITE_DISABLED"
    host = make(tmp_path, write=True)
    host.call("fake.save", {"path": "a.txt"})
    assert refused(host.call, "fake.save", {"path": "a.txt"}).code == "EXISTS"
    host.call("fake.save", {"path": "a.txt", "overwrite": True})
    assert refused(host.call, "fake.save", {"path": "no/a.txt"}).code == "NOT_FOUND"
    with pytest.raises(PathRefused):
        Roots((tmp_path,), allow_write=True).resolve_write("a.txt:stream")


def test_a_long_call_in_one_domain_does_not_block_another():
    started, release = threading.Event(), threading.Event()

    class Slow(fake_provider.Provider):
        domain = "slow"

        def open(self, context):
            session = super().open(context)
            session.do_state = lambda: (started.set(), release.wait(20), {"ok": True})[2]
            return session

    host = Host({"fake": fake_provider.provider, "slow": Slow}, Roots(()))
    worker = threading.Thread(target=host.call, args=("slow.state",))
    worker.start()
    try:
        assert started.wait(10)
        assert host.call("fake.state") == {"value_m": 0.0}
    finally:
        release.set()
        worker.join()


def test_contract_violations_are_refused():
    def change(**values):
        return type("P", (fake_provider.Provider,), values)()

    first = fake_provider.Provider.operations[0]
    open_schema = {"type": "object", "properties": {}}
    for provider in (change(contract=2), change(domain="other"), change(guide=""), change(guide="x" * 1501),
                     change(operations=()), change(operations=(first, first)), change(open=None),
                     change(operations=({**first, "effect": "delete"},)), change(operations=({**first, "more": 1},)),
                     change(operations=({**first, "name": "a__b"},)), change(operations=({**first, "input_schema": open_schema},))):
        with pytest.raises(ContractError):
            check_provider("fake", provider)


def test_discovery_refuses_a_missing_domain():
    assert "fake" in discover(None, {"fake": "fake_provider:provider"})
    with pytest.raises(ValueError, match="no installed provider for nothing"):
        discover(("nothing",))


def test_conformance_check(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(Path(__file__).parent), os.environ.get("PYTHONPATH", "")]))
    assert check_target("fake", "fake_provider:provider") == []
    pytest.importorskip("numpy")
    assert "imports numpy" in check_target("fake", "fake_provider:eager")[0]


def test_the_model_reads_a_small_tool_list():
    size = len(INSTRUCTIONS) + sum(len(tool.model_dump_json(by_alias=True, exclude_none=True)) for tool in COMPACT_TOOLS)
    assert size < 4_000  # about 1000 tokens, whatever the number of domains


def test_direct_mode_has_typed_tools_and_hides_disabled_ones(tmp_path):
    names = {tool.name: tool for tool in Tools(make(), "direct").tools}
    assert "fake__set_value" in names and "fake__save" not in names
    assert names["fake__state"].annotations.read_only_hint and not names["fake__set_value"].annotations.read_only_hint
    writing = Tools(make(tmp_path, write=True), "direct")
    assert "fake__save" in {tool.name for tool in writing.tools}
    assert not writing.call("fake__set_value", {"value": 3}).is_error
    assert writing.call("any_find", {}).is_error


def test_read_only_mappings_in_results_and_refusals_are_sent_as_plain_json():
    from types import MappingProxyType

    from anyxmcp.host import dumps, error_record

    nested = MappingProxyType({"a": (MappingProxyType({"b": 1}),)})
    assert dumps(nested) == '{"a":[{"b":1}]}'
    error = ValueError("no")
    error.code, error.details = "NOPE", nested
    assert dumps(error_record(error)) == '{"code":"NOPE","message":"no","details":{"a":[{"b":1}]}}'


# -- round 1 of the independent review --------------------------------------
def test_an_edit_with_an_unusable_reply_is_reported_as_done():
    tools = Tools(make(max_result_bytes=1000))
    made = tools.call("any_run", {"operation": "fake.big", "arguments": {"size": 5000}})
    body = json.loads(made.content[0].text)
    assert not made.is_error and body["operation_was_done"] is True and "5002 bytes" in body["reply_omitted"]
    made = tools.call("any_run", {"operation": "fake.surrogate", "arguments": {}})
    assert not made.is_error and json.loads(made.content[0].text)["operation_was_done"] is True


def test_every_reply_is_bounded():
    host = make(max_result_bytes=1000)
    tools = Tools(host)
    for name, arguments in (("any_describe", {"names": [f"fake.{n}" for n in ("state", "set_value", "save", "big", "fail")]}),
                            ("any_read", {"operation": "z" * 5000 + ".a"}), ("any_read", {"operation": "fake." + "z" * 5000}),
                            ("any_read", {"operation": "fake.fail", "arguments": {"kind": "long"}})):
        made = tools.call(name, arguments)
        assert made.is_error and len(made.content[0].text.encode()) <= 1000, name


def test_the_reply_is_fixed_while_the_domain_is_locked():
    host = make()
    text = host.call_text("fake.live")
    host.call("fake.set_value", {"value": 9})
    assert json.loads(text) == {"value": 0.0}


def test_whole_floats_are_not_integers():
    assert refused(make().call, "fake.big", {"size": 2.0}).code == "BAD_ARGUMENTS"


def test_a_stalled_provider_load_does_not_block_a_loaded_domain():
    entered, release = threading.Event(), threading.Event()

    def slow():
        entered.set()
        assert release.wait(20)
        return fake_provider.named("slow")

    host = Host({"fake": fake_provider.provider, "slow": slow}, Roots(()))
    host.call("fake.state")
    worker = threading.Thread(target=host.provider, args=("slow",))
    worker.start()
    assert entered.wait(10)
    done = threading.Event()
    threading.Thread(target=lambda: (host.call("fake.state"), done.set()), daemon=True).start()
    assert done.wait(5)
    release.set()
    worker.join(10)


def test_writes_of_all_domains_wait_for_each_other(tmp_path):
    host = Host({"fake": fake_provider.provider, "other": lambda: fake_provider.named("other")}, Roots((tmp_path,), allow_write=True))
    codes = []

    def save(domain):
        try:
            host.call(f"{domain}.slow_save", {"path": "a.txt"})
            codes.append("saved")
        except ValueError as error:
            codes.append(error.code)

    threads = [threading.Thread(target=save, args=(name,)) for name in ("fake", "other")]
    [thread.start() for thread in threads]
    [thread.join(20) for thread in threads]
    assert sorted(codes) == ["EXISTS", "saved"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path rules")
@pytest.mark.parametrize("path", ["C:a.txt", "COM1", "nul", "NUL.txt", "sub/AUX", "a.txt.", "a.txt "])
def test_windows_names_that_mean_something_else_are_refused(tmp_path, path):
    (tmp_path / "a.txt").write_text("x")
    roots = Roots((tmp_path,), allow_write=True)
    assert refused(roots.resolve_write, path, True).code == "BAD_PATH"
    assert refused(roots.resolve_read, path).code == "BAD_PATH"


def test_a_sibling_that_differs_only_in_case_is_outside(tmp_path, monkeypatch):
    from anyxmcp import paths

    root = tmp_path / "models"
    root.mkdir()
    roots = Roots((root,))
    # As in a case-sensitive Windows folder: the resolved path keeps its own case.
    sibling = tmp_path / "Models" / "part.txt"
    monkeypatch.setattr(paths, "_resolved", lambda path: sibling)
    assert refused(roots.resolve_read, str(sibling)).code == "OUTSIDE_ROOT"


def test_the_direct_mode_hint_names_no_missing_tool():
    made = Tools(make(), "direct").call("fake__set_value", {})
    assert made.is_error and "any_describe" not in made.content[0].text


def test_check_finds_a_forbidden_import_and_a_duplicate_domain(monkeypatch, capsys):
    import anyxmcp.contract as contract
    from anyxmcp.check import check_target
    from anyxmcp.cli import main

    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([os.path.dirname(__file__), os.environ.get("PYTHONPATH", ""), *sys.path]))
    for factory, found in (("hosted", "using the provider imports anyxmcp"), ("late", "using the provider imports anyxmcp"),
                           ("on_demand", "source imports mcp or anyxmcp")):
        assert any(found in problem for problem in check_target("fake", f"hosted_provider:{factory}")), factory

    class Point:
        name, value = "fake", "fake_provider:provider"

        def load(self):
            return fake_provider.provider

    monkeypatch.setattr(contract, "entry_points", lambda group: [Point(), Point()])
    assert main(["check", "--domains", "fake"]) == 1
    assert "more than one" in capsys.readouterr().out


def test_providers_under_the_old_group_name_are_found_once(monkeypatch):
    import anyxmcp.contract as contract
    from importlib.metadata import EntryPoint

    def point(name, value, group):
        return EntryPoint(name, value, group)

    new, old = "anyxmcp.providers", "anymcp.providers"
    installed = {new: [point("moved", "fake_provider:provider", new), point("two", "fake_provider:provider", new)],
                 old: [point("moved", "fake_provider:provider", old), point("two", "other:provider", old),
                       point("not_yet", "fake_provider:provider", old)]}
    monkeypatch.setattr(contract, "entry_points", lambda group: installed[group])
    loaders = discover()
    assert sorted(loaders) == ["moved", "not_yet", "two"]
    for name in ("moved", "not_yet"):
        assert loaders[name]() is not None
    with pytest.raises(ContractError, match="more than one"):
        loaders["two"]()


def test_the_readme_example_conforms(tmp_path, monkeypatch):
    from pathlib import Path

    from anyxmcp.check import check_target

    text = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    (tmp_path / "readme_example.py").write_text(text.split("```python\n", 1)[1].split("```", 1)[0], encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")]))
    assert check_target("example", "readme_example:provider") == []


# -- round 2 ----------------------------------------------------------------
def test_a_cyclic_reply_of_an_edit_is_reported_as_done():
    host = make()
    assert host.call("fake.cyclic")["operation_was_done"] is True
    assert host.call("fake.state") == {"value_m": 1.0}


def test_the_byte_limit_leaves_room_for_every_fallback():
    assert "1000" in str(refused(make, max_result_bytes=999))
    tools = Tools(make(max_result_bytes=1000))
    made = tools.call("any_read", {"operation": "fake.fail", "arguments": {"kind": "odd path"}})
    assert json.loads(made.content[0].text)["error"]["code"] == "TYPED"


def test_a_number_no_float_can_hold_is_refused():
    assert refused(make().call, "fake.set_value", {"value": 10**400}).code == "BAD_ARGUMENTS"
    assert refused(make().call, "fake.set_value", {"value": {"deep": [-(10**400)]}}).code == "BAD_ARGUMENTS"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path rules")
@pytest.mark.parametrize("path", ["\\a.txt", "/a.txt"])
def test_a_rooted_path_without_a_drive_is_refused(tmp_path, path):
    (tmp_path / "a.txt").write_text("x")
    assert refused(Roots((tmp_path.anchor,)).resolve_read, path).code == "BAD_PATH"


def test_dots_inside_the_root_are_refused(tmp_path):
    # With a link, "link/../a.txt" is another file for the system than in the text.
    (tmp_path / "a.txt").write_text("x")
    (tmp_path / "sub").mkdir()
    roots = Roots((tmp_path,))
    assert refused(roots.resolve_read, "sub/../a.txt").code == "BAD_PATH"
    assert refused(roots.resolve_read, "../a.txt").code == "OUTSIDE_ROOT"
    assert roots.resolve_read("./a.txt").read_text() == "x"


def test_a_schema_cannot_choose_another_dialect():
    raw = fake_provider.Provider()
    raw.operations = ({**raw.operations[0], "input_schema": {**raw.operations[0]["input_schema"], "properties": {
        "n": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "integer", "description": "n"}}}},)
    with pytest.raises(ContractError, match="schema"):
        check_provider("fake", raw)


# -- round 3 ----------------------------------------------------------------
@pytest.mark.parametrize("kind", ["surrogate key", "long key", "cyclic", "nan", "object"])
def test_no_reply_of_an_edit_can_hide_that_it_was_done(kind):
    tools = Tools(make(max_result_bytes=1000))
    made = tools.call("any_run", {"operation": "fake.odd_edit", "arguments": {"kind": kind}})
    text = made.content[0].text
    assert not made.is_error and json.loads(text)["operation_was_done"] is True and len(text.encode()) <= 1000


@pytest.mark.parametrize("kind", ["control characters", "odd path", "long", "cyclic details", "odd code"])
def test_every_refusal_is_sent_within_the_limit(kind):
    made = Tools(make(max_result_bytes=1000)).call("any_read", {"operation": "fake.fail", "arguments": {"kind": kind}})
    text = made.content[0].text
    assert made.is_error and len(text.encode()) <= 1000 and json.loads(text)["error"]["code"]


@pytest.mark.parametrize("path", ["a.txt/", "a.txt//", "sub/", "a.txt/.", "a.txt/./", "a.txt//.", "."])
def test_a_folder_spelling_is_no_file(tmp_path, path):
    (tmp_path / "a.txt").write_text("x")
    roots = Roots((tmp_path,), allow_write=True)
    assert refused(roots.resolve_write, path, True).code == "BAD_PATH"
    assert refused(roots.resolve_read, path).code == "BAD_PATH"


def test_an_argument_may_be_called_schema():
    raw = fake_provider.Provider()
    raw.operations = ({**raw.operations[0], "input_schema": {**raw.operations[0]["input_schema"], "properties": {
        "$schema": {"type": "string", "description": "a name", "enum": [{"$schema": "data"}]}}}},)
    assert check_provider("fake", raw)


@pytest.mark.parametrize("extra", [
    {"dependentRequired": {"$schema": ["name"]}}, {"dependentSchemas": {"$schema": {"required": ["name"]}}},
    {"patternProperties": {"$schema": {"type": "string"}}}, {"x-note": {"$schema": "data"}},
])
def test_an_argument_called_schema_may_have_any_rule(extra):
    raw = fake_provider.Provider()
    schema = {**raw.operations[0]["input_schema"], **extra}
    raw.operations = ({**raw.operations[0], "input_schema": schema},)
    assert check_provider("fake", raw)


@pytest.mark.parametrize("inner", [
    {"$schema": "x"}, {"items": {"$schema": "x"}}, {"anyOf": [{"$schema": "x"}]},
    {"properties": {"a": {"$schema": "x"}}}, {"not": {"$schema": "x"}},
])
def test_a_dialect_inside_a_schema_is_still_refused(inner):
    raw = fake_provider.Provider()
    schema = {**raw.operations[0]["input_schema"], "properties": {"a": inner}}
    raw.operations = ({**raw.operations[0], "input_schema": schema},)
    with pytest.raises(ContractError):
        check_provider("fake", raw)


# -- the order of calls -------------------------------------------------------
def _run_turns(plan):
    """Start (name, domain, effect, seconds) in this order; return the start order and what overlapped."""

    import anyio

    from anyxmcp.server import Turns

    started, active, overlaps = [], {}, []

    async def run():
        turns = Turns()

        async def one(name, domain, effect, seconds):
            async def look_up():
                await anyio.sleep(0)
                return effect

            async with turns.take(domain, look_up):
                started.append(name)
                overlaps.extend((other, name) for other in active)
                active[name] = effect
                await anyio.sleep(seconds)
                del active[name]

        with anyio.fail_after(10):
            async with anyio.create_task_group() as group:
                for item in plan:
                    group.start_soon(one, *item)

    anyio.run(run)
    return started, overlaps


def test_an_edit_does_not_overtake_a_save_that_waits():
    started, _ = _run_turns([("long", "a", "write", 0.2), ("save", "b", "write", 0), ("edit", "b", "edit", 0)])
    assert started == ["long", "save", "edit"]


def test_a_read_overtakes_only_waiting_saves():
    started, _ = _run_turns([("long", "a", "write", 0.2), ("save", "b", "write", 0), ("read", "b", "read", 0),
                             ("edit", "b", "edit", 0), ("late read", "b", "read", 0)])
    assert started == ["long", "read", "save", "edit", "late read"]


def test_writes_run_alone_and_domains_side_by_side():
    started, overlaps = _run_turns([("w1", "a", "write", 0.1), ("w2", "b", "write", 0.1), ("solve", "c", "compute", 0.3)])
    assert started == ["w1", "solve", "w2"] and ("w1", "w2") not in overlaps and ("w1", "solve") in overlaps


def test_a_cancelled_or_failed_call_gives_its_turn_away():
    import anyio

    from anyxmcp.server import Turns

    async def run():
        turns, seen = Turns(), []

        async def write():
            return "write"

        async def fail():
            raise RuntimeError("cannot load")

        with anyio.fail_after(5):
            async with turns.take("a", write):
                with anyio.move_on_after(0.05):
                    async with turns.take("b", write):
                        seen.append("never")
                with pytest.raises(RuntimeError):
                    async with turns.take("b", fail):
                        seen.append("never")
            async with turns.take("b", write):
                seen.append("ran")
        assert seen == ["ran"]

    anyio.run(run)


def test_saves_run_in_the_order_they_were_sent_across_domains():
    # The first domain is busy when its save arrives; both saves may name one file.
    started, _ = _run_turns([("read", "a", "read", 0.2), ("save a", "a", "write", 0), ("save b", "b", "write", 0),
                             ("solve", "c", "compute", 0)])
    assert started == ["read", "solve", "save a", "save b"]


def test_later_saves_do_not_keep_an_earlier_one_waiting():
    plan = [("read 0", "a", "read", 0.05), ("save", "a", "write", 0)]
    for i in range(1, 6):
        plan += [(f"read {i}", "a", "read", 0.05), (f"other {i}", "b", "write", 0.05)]
    started, _ = _run_turns(plan)
    assert started[:2] == ["read 0", "save"]


def test_a_save_waits_for_an_earlier_call_whose_effect_is_not_known_yet():
    import anyio

    from anyxmcp.server import Turns

    async def run():
        turns, order = Turns(), []

        async def slow():
            await anyio.sleep(0.2)
            return "write"

        async def quick():
            return "write"

        async def one(name, domain, look_up):
            async with turns.take(domain, look_up):
                order.append(name)

        with anyio.fail_after(5):
            async with anyio.create_task_group() as group:
                group.start_soon(one, "first", "cold", slow)
                group.start_soon(one, "second", "warm", quick)
        assert order == ["first", "second"]

    anyio.run(run)
