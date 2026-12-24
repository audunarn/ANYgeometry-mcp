"""Transport-independent host: find, describe and call operations."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import nullcontext
from difflib import get_close_matches
import json
import logging
from math import isfinite
from threading import RLock
from typing import Any

from .contract import Operation, Provider, check_provider
from .paths import Roots

MAX_RESULT_BYTES = 60_000
MAX_DESCRIBE = 12
MAX_MESSAGE = 2_000
MIN_RESULT_BYTES = 1_000
_log = logging.getLogger("anyxmcp")


class HostError(ValueError):
    def __init__(self, code: str, message: str, *, path: str | None = None, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code, self.path, self.details = code, path, dict(details or {})


def dumps(value: object) -> str:
    """Compact strict JSON: string keys only, no NaN or infinity."""

    def plain(item: object, where: str) -> Any:
        if item is None or isinstance(item, (str, bool, int)):
            return item
        if isinstance(item, float):
            if not isfinite(item):
                raise ValueError(f"non-finite number at {where}")
            return item
        if isinstance(item, Mapping):
            for key in item:
                if not isinstance(key, str):
                    raise ValueError(f"non-string key {key!r} at {where}")
            return {key: plain(child, f"{where}.{key}") for key, child in item.items()}
        if isinstance(item, (list, tuple)):
            return [plain(child, f"{where}[{index}]") for index, child in enumerate(item)]
        raise ValueError(f"{type(item).__name__} at {where} is not a JSON value")

    text = json.dumps(plain(value, "$"), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    text.encode("utf-8")  # a lone surrogate raises here, not in the transport
    return text


def _check_size(value: object) -> None:
    """Refuse an integer that no float can hold; it would break any later calculation."""

    if isinstance(value, int):
        try:
            float(value)
        except OverflowError:
            raise ValueError("a number is too large") from None
    elif isinstance(value, Mapping):
        for item in value.values():
            _check_size(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_size(item)


def _short(text: str) -> str:
    return text if len(text) <= MAX_MESSAGE else text[:MAX_MESSAGE] + "..."


def error_reply(error: BaseException, limit: int = MAX_RESULT_BYTES) -> str:
    """The error as JSON text of at most ``limit`` bytes, whatever the error holds."""

    record = error_record(error)
    record["message"] = _short(record["message"])
    try:
        text = dumps({"error": record})
        if len(text.encode("utf-8")) <= limit:
            return text
    except (ValueError, RecursionError):
        pass

    def plain(value: str, size: int) -> str:
        return "".join(item for item in value if " " <= item <= "~" and item not in '"\\')[:size]

    return dumps({"error": {"code": plain(record["code"], 64) or "REFUSED",
                            "message": plain(record["message"], 400) or "refused; the reason cannot be shown"}})


def error_record(error: BaseException) -> dict[str, Any]:
    code = getattr(error, "code", None)
    if isinstance(code, str) and code:
        made: dict[str, Any] = {"code": code, "message": getattr(error, "message", None) or str(error)}
        if isinstance(getattr(error, "path", None), str):
            made["path"] = error.path
        details = getattr(error, "details", None)
        if isinstance(details, Mapping) and details:
            try:
                dumps(details)
                made["details"] = dict(details)
            except (ValueError, RecursionError):
                pass
        return made
    if isinstance(error, (ValueError, TypeError, LookupError, ArithmeticError, PermissionError, NotImplementedError)):
        return {"code": "REFUSED", "message": f"{type(error).__name__}: {error}"}
    return {"code": "INTERNAL", "message": f"{type(error).__name__}: {error}"}


class Host:
    def __init__(self, loaders: Mapping[str, Callable[[], Any]], roots: Roots, *, max_result_bytes: int = MAX_RESULT_BYTES) -> None:
        self._loaders = dict(loaders)
        self._roots = roots
        self.limit = int(max_result_bytes)
        if self.limit < MIN_RESULT_BYTES:
            raise ValueError(f"the result limit must be at least {MIN_RESULT_BYTES} bytes")
        self._providers: dict[str, Provider] = {}
        self._broken: dict[str, str] = {}
        self._sessions: dict[str, Any] = {}
        # A session is used by one call at a time; other domains stay available,
        # also while a provider is loading.
        self._load_locks = {name: RLock() for name in self._loaders}
        self._domain_locks = {name: RLock() for name in self._loaders}
        # "The file does not exist yet" must still hold when it is written.
        self._write_lock = RLock()

    @property
    def domains(self) -> tuple[str, ...]:
        return tuple(self._loaders)

    def provider(self, domain: str) -> Provider:
        if domain not in self._loaders:
            raise HostError("UNKNOWN_DOMAIN", f"no domain {_short(repr(domain))}", details={"domains": list(self._loaders)})
        with self._load_locks[domain]:
            if domain in self._broken:
                raise HostError("DOMAIN_UNAVAILABLE", f"{domain}: {self._broken[domain]}")
            if domain not in self._providers:
                try:
                    self._providers[domain] = check_provider(domain, self._loaders[domain]())
                except Exception as error:
                    _log.exception("provider %s is unavailable", domain)
                    self._broken[domain] = f"{type(error).__name__}: {error}"
                    raise HostError("DOMAIN_UNAVAILABLE", f"{domain}: {self._broken[domain]}") from error
            return self._providers[domain]

    def loaded(self, domain: str) -> bool:
        return domain in self._providers or domain in self._broken

    def _available(self, operation: Operation) -> bool:
        return operation.effect != "write" or self._roots.allow_write

    def operation(self, name: object) -> Operation:
        if not isinstance(name, str) or "." not in name:
            raise HostError("UNKNOWN_OPERATION", "an operation is named 'domain.name'", details={"domains": list(self._loaders)})
        domain, _, short = name.partition(".")
        provider = self.provider(domain)
        if short not in provider.operations:
            near = get_close_matches(short, provider.operations, n=5, cutoff=0.4)
            raise HostError("UNKNOWN_OPERATION", f"no operation {_short(name)!r}",
                            details={"similar": [f"{domain}.{item}" for item in near]})
        return provider.operations[short]

    # -- the four tools -------------------------------------------------
    def find(self, query: str = "", domain: str | None = None) -> dict[str, Any]:
        names = self.domains if domain is None else (domain,)
        words = [word for word in query.lower().replace(".", " ").replace("_", " ").split() if word]
        if not words and domain is None:
            listed = []
            for name in names:
                try:
                    made = self.provider(name)
                    listed.append({"domain": name, "summary": made.summary, "operations": len(made.operations)})
                except HostError as error:
                    listed.append({"domain": name, "unavailable": str(error)})
            return {"domains": listed, "next": "any_describe(['<domain>']) gives the guide and operation list"}
        hits: list[tuple[int, str, dict[str, str]]] = []
        unavailable = []
        for name in names:
            try:
                made = self.provider(name)
            except HostError as error:
                if domain is not None:
                    raise
                unavailable.append(str(error))
                continue
            for item in made.operations.values():
                title = item.full_name.replace(".", " ").replace("_", " ")
                text = f"{title} {item.summary} {made.summary}".lower()
                found = [word for word in words if word in text]
                if words and not found:
                    continue
                score = 10 * len(found) + sum(word in title for word in found)
                hits.append((-score, item.full_name, self._line(item)))
        hits.sort(key=lambda hit: hit[:2])
        result: dict[str, Any] = {"operations": [hit[2] for hit in hits[:20]], "total": len(hits)}
        if unavailable:
            result["unavailable"] = unavailable
        return result

    def _line(self, item: Operation) -> dict[str, str]:
        made = {"name": item.full_name, "effect": item.effect, "summary": item.summary}
        if not self._available(item):
            made["disabled"] = "needs --allow-write"
        return made

    def describe(self, names: list[str]) -> dict[str, Any]:
        if not names or len(names) > MAX_DESCRIBE:
            raise HostError("BAD_ARGUMENTS", f"give 1 to {MAX_DESCRIBE} names")
        made: dict[str, Any] = {}
        for name in names:
            if isinstance(name, str) and "." not in name:
                provider = self.provider(name)
                made[name] = {"version": provider.version, "guide": provider.guide,
                              "operations": [self._line(item) for item in provider.operations.values()]}
            else:
                item = self.operation(name)
                made[name] = {**self._line(item), "arguments": item.input_schema}
                del made[name]["name"]
        return made

    def call(self, name: object, arguments: object = None, *, reading: bool | None = None) -> Any:
        return json.loads(self.call_text(name, arguments, reading=reading))

    def call_text(self, name: object, arguments: object = None, *, reading: bool | None = None,
                  before_start: Callable[[], object] = lambda: None) -> str:
        """Validate and run one operation; return its reply as JSON text.

        ``reading`` is the kind of tool used.  ``before_start`` runs when all
        waiting is over and may raise to give the call up.  The text is made while the domain
        is locked, so a later call cannot change a reply on its way out.
        """

        item = self.operation(name)
        if reading is not None and reading != (item.effect == "read"):
            tool = "any_read" if item.effect == "read" else "any_run"
            raise HostError("WRONG_TOOL", f"{item.full_name} has effect {item.effect!r}; use {tool}")
        if not self._available(item):
            raise HostError("WRITE_DISABLED", "writing files is off; start the server with --allow-write")
        arguments = {} if arguments is None else arguments
        self._validate(item, arguments)
        changed = item.effect != "read"
        with self._domain_locks[item.domain], self._write_lock if item.effect == "write" else nullcontext():
            before_start()
            session = self._sessions.get(item.domain)
            if session is None:
                session = self._sessions[item.domain] = self.provider(item.domain).open(self._roots.context())
            result = session.call(item.name, arguments)
            try:
                text = dumps(result)
            except (ValueError, RecursionError) as error:
                _log.error("%s returned an invalid result: %s", item.full_name, error)
                code, problem = "BAD_RESULT", f"{item.full_name} returned an invalid result"
            else:
                size = len(text.encode("utf-8"))
                if size <= self.limit:
                    return text
                code, problem = "RESULT_TOO_LARGE", f"the result is {size} bytes; the limit is {self.limit}"
        if changed:
            # Not an error: the caller would repeat an edit that was made.  The
            # text holds nothing of the reply, so it can always be sent.
            return dumps({"operation_was_done": True, "reply_omitted": problem + ". Do not repeat the operation; read the state instead"})
        raise HostError(code, problem + (". Ask for fewer items or less detail" if code == "RESULT_TOO_LARGE" else ""))

    @staticmethod
    def _validate(item: Operation, arguments: object) -> None:
        try:
            dumps(arguments)
            _check_size(arguments)
        except (ValueError, RecursionError) as error:
            raise HostError("BAD_ARGUMENTS", str(error)) from error
        errors = sorted(item.validator.iter_errors(arguments), key=lambda error: list(map(str, error.absolute_path)))
        if errors:
            problems = [f"{error.json_path}: {error.message[:300]}" for error in errors[:5]]
            raise HostError("BAD_ARGUMENTS", "; ".join(problems), details={"operation": item.full_name})

    def close(self) -> None:
        for name, session in list(self._sessions.items()):
            try:
                session.close()
            except Exception:
                _log.exception("closing %s failed", name)
        self._sessions.clear()
