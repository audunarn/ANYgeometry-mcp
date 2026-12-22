"""A small provider used by the host tests."""

import subprocess
import sys
import time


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
        if hasattr(self, "live"):
            self.live["value"] = value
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
        if kind == "control characters":
            raise ValueError("\0" * 400)
        if kind in ("cyclic details", "odd code"):
            error = ValueError("typed")
            error.code, error.details = "TYPED" if kind == "cyclic details" else "\ud800" * 900, {}
            error.details["self"] = error.details
            raise error
        if kind == "odd path":
            error = ValueError("typed")
            error.code, error.path = "TYPED", "\ud800"
            raise error
        if kind == "long":
            raise ValueError("long " * 5000)
        raise RuntimeError("defect")

    def do_big(self, size):
        self.value += 1
        return "x" * size

    def do_surrogate(self):
        self.value += 1
        return {"label": "\ud800"}

    def do_long_text(self):
        return "x" * 2000

    def do_wait(self):
        time.sleep(3)
        return {"done": True}

    def do_odd_edit(self, kind):
        self.value += 1
        if kind == "cyclic":
            return self.do_cyclic()
        return {"surrogate key": {"from \udcff": float("nan")}, "long key": {"k" * 1200: float("nan")},
                "nan": float("nan"), "object": object()}[kind]

    def do_cyclic(self):
        self.value += 1
        made = []
        made.append(made)
        return made

    def do_very_slow_save(self, path):
        target = self.context["resolve_write"](path, False)
        time.sleep(4)
        target.write_text("x")
        return {"saved": path}

    def do_live(self):
        return self.__dict__.setdefault("live", {"value": self.value})

    def do_slow_save(self, path):
        target = self.context["resolve_write"](path, False)
        time.sleep(0.5)
        target.write_text("x")
        return {"saved": path}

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
        {"name": "surrogate", "summary": "Edit, then reply with text that is not valid", "effect": "edit", "input_schema": _schema()},
        {"name": "long_text", "summary": "Reply with 2000 characters", "effect": "read", "input_schema": _schema()},
        {"name": "wait", "summary": "Take a while", "effect": "compute", "input_schema": _schema()},
        {"name": "odd_edit", "summary": "Edit, then reply with something that cannot be sent", "effect": "edit",
         "input_schema": _schema({"kind": TEXT}, ["kind"])},
        {"name": "cyclic", "summary": "Edit, then reply with a list that holds itself", "effect": "edit", "input_schema": _schema()},
        {"name": "very_slow_save", "summary": "Write after a long wait", "effect": "write", "input_schema": _schema({"path": TEXT}, ["path"])},
        {"name": "live", "summary": "Reply with an object the session keeps changing", "effect": "read", "input_schema": _schema()},
        {"name": "slow_save", "summary": "Check, wait, then write", "effect": "write", "input_schema": _schema({"path": TEXT}, ["path"])},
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


def named(domain):
    made = Provider()
    made.domain = domain
    return made


def hosted():
    import anymcp  # noqa: F401

    return Provider()


def _native(text):
    import ctypes

    (ctypes.cdll.ucrtbase if sys.platform == "win32" else ctypes.CDLL(None)).puts(text.encode())


def chatty():
    print("factory banner")
    _native("native factory banner")

    class Loud(Session):
        def close(self):
            print("closing banner")
            _native("native closing banner")

    made = Provider()
    made.open = Loud
    return made


def other():
    return named("other")


def slow_to_load():
    time.sleep(6)
    return named("slow")
