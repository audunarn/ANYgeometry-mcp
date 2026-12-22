"""A small provider used by the host tests."""

import subprocess
import sys


class Refused(ValueError):
    code = "NO_SUCH_THING"
    path = "$.name"
    details = {"known": ["a"]}


def _schema(properties=None, required=()):
    return {"type": "object", "additionalProperties": False, "properties": properties or {}, "required": list(required)}


NUMBER = {"type": "number", "description": "a value, m"}
TEXT = {"type": "string", "description": "text"}


class Session:
    def __init__(self, context):
        self.context, self.value, self.closed = context, 0.0, False

    def call(self, name, arguments):
        return getattr(self, "do_" + name)(**arguments)

    def close(self):
        self.closed = True

    def do_state(self):
        return {"value_m": self.value}

    def do_set_value(self, value):
        self.value = value
        return {"value_m": value}

    def do_noisy(self):
        print("this must not reach the protocol")
        subprocess.run([sys.executable, "-c", "print('nor this')"], check=True)
        return {"done": True}

    def do_fail(self, kind):
        if kind == "typed":
            raise Refused("nothing called b")
        if kind == "value":
            raise ValueError("thickness must be positive")
        if kind == "nan":
            return {"x": float("nan")}
        raise RuntimeError("defect")

    def do_big(self, size):
        self.value += 1
        return "x" * size

    def do_read_text(self, path):
        return {"text": self.context["resolve_read"](path).read_text()}

    def do_save(self, path, overwrite=False):
        self.context["resolve_write"](path, overwrite).write_text(str(self.value))
        return {"saved": path}


class Provider:
    contract, domain, version = 1, "fake", "1.2"
    summary = "Fake domain for tests"
    guide = "Set a value, then read the state. Units: m."
    operations = (
        {"name": "state", "summary": "Read the value", "effect": "read", "input_schema": _schema()},
        {"name": "set_value", "summary": "Set the value", "effect": "edit", "input_schema": _schema({"value": NUMBER}, ["value"])},
        {"name": "noisy", "summary": "Print from here and from a child", "effect": "compute", "input_schema": _schema()},
        {"name": "fail", "summary": "Fail in a chosen way", "effect": "read", "input_schema": _schema({"kind": TEXT}, ["kind"])},
        {"name": "big", "summary": "Return much text", "effect": "edit",
         "input_schema": _schema({"size": {"type": "integer", "description": "characters"}}, ["size"])},
        {"name": "read_text", "summary": "Read a text file", "effect": "read", "input_schema": _schema({"path": TEXT}, ["path"])},
        {"name": "save", "summary": "Save the value", "effect": "write",
         "input_schema": _schema({"path": TEXT, "overwrite": {"type": "boolean"}}, ["path"])},
    )

    def open(self, context):
        return Session(context)


def provider():
    return Provider()


def broken():
    raise ImportError("no module named numerics")


def eager():
    import numpy  # noqa: F401

    return Provider()
