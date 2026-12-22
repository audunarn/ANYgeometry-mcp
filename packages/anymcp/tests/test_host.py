import os
from pathlib import Path
import threading

import pytest

import fake_provider
from anymcp.check import check_target
from anymcp.contract import ContractError, check_provider, discover
from anymcp.host import Host, HostError
from anymcp.paths import PathRefused, Roots
from anymcp.server import COMPACT_TOOLS, INSTRUCTIONS, Tools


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
    assert listed["fake"]["operations"] == 7
    found = host.find("set value")
    assert found["operations"][0]["name"] == "fake.set_value"
    assert "gone" in found["unavailable"][0]
    assert refused(host.call, "gone.x").code == "DOMAIN_UNAVAILABLE"


def test_describe_gives_guide_and_schema():
    made = make().describe(["fake", "fake.set_value", "fake.save"])
    assert "Units: m" in made["fake"]["guide"] and len(made["fake"]["operations"]) == 7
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


def test_a_too_large_result_says_that_the_operation_was_done():
    host = make(max_result_bytes=100)
    error = refused(host.call, "fake.big", {"size": 200})
    assert error.code == "RESULT_TOO_LARGE" and error.details["operation_was_done"] is True
    assert host.call("fake.state") == {"value_m": 1.0}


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

    from anymcp.host import dumps, error_record

    nested = MappingProxyType({"a": (MappingProxyType({"b": 1}),)})
    assert dumps(nested) == '{"a":[{"b":1}]}'
    error = ValueError("no")
    error.code, error.details = "NOPE", nested
    assert dumps(error_record(error)) == '{"code":"NOPE","message":"no","details":{"a":[{"b":1}]}}'
