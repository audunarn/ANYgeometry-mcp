"""Provider contract version 1: discovery and structural checks."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib import import_module
from importlib.metadata import entry_points
import re
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.validators import extend
from jsonschema.exceptions import SchemaError

CONTRACT = 1
GROUP = "anyxmcp.providers"
# The name before the rename; read so that packages installed earlier keep working.
OLD_GROUP = "anymcp.providers"
EFFECTS = ("read", "edit", "compute", "write")
MAX_SUMMARY = 160
MAX_GUIDE = 1500

_NAME = re.compile(r"[a-z][a-z0-9_]*\Z")
_OPERATION_KEYS = {"name", "summary", "effect", "input_schema"}


# JSON Schema takes 2.0 for an integer, but a provider would get a float.
_Validator = extend(Draft202012Validator, type_checker=Draft202012Validator.TYPE_CHECKER.redefine(
    "integer", lambda _checker, value: isinstance(value, int) and not isinstance(value, bool)))


class ContractError(ValueError):
    """A provider does not follow the contract."""


@dataclass(frozen=True)
class Operation:
    domain: str
    name: str
    summary: str
    effect: str
    input_schema: Mapping[str, Any]
    validator: Draft202012Validator = field(repr=False, compare=False)

    @property
    def full_name(self) -> str:
        return f"{self.domain}.{self.name}"


@dataclass(frozen=True)
class Provider:
    domain: str
    version: str
    summary: str
    guide: str
    operations: Mapping[str, Operation]
    open: Callable[[Mapping[str, Any]], Any]


def _line(value: object, what: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\n" in value:
        raise ContractError(f"{what} must be one non-empty line of at most {limit} characters")
    return value


# Where JSON Schema 2020-12 (and the older drafts) holds a schema or a list of
# schemas, and where it holds schemas under names.  Everything else is data.
_SCHEMAS = ("items", "prefixItems", "additionalItems", "unevaluatedItems", "contains", "additionalProperties",
            "unevaluatedProperties", "propertyNames", "contentSchema", "allOf", "anyOf", "oneOf", "not", "if", "then", "else")
_NAMED_SCHEMAS = ("properties", "patternProperties", "dependentSchemas", "dependencies", "$defs", "definitions")


def _names_dialect(schema: object) -> bool:
    """True if a schema, or one inside it, has the keyword ``$schema``."""

    if isinstance(schema, (list, tuple)):
        return any(map(_names_dialect, schema))
    if not isinstance(schema, Mapping):
        return False
    named = [schema[key] for key in _NAMED_SCHEMAS if isinstance(schema.get(key), Mapping)]
    return "$schema" in schema or any(_names_dialect(schema.get(key)) for key in _SCHEMAS) or any(
        _names_dialect(list(group.values())) for group in named)


def _operation(domain: str, raw: object) -> Operation:
    if not isinstance(raw, Mapping) or set(raw) != _OPERATION_KEYS:
        raise ContractError(f"{domain}: an operation must have exactly the keys {sorted(_OPERATION_KEYS)}")
    name = raw["name"]
    if not isinstance(name, str) or not _NAME.match(name):
        raise ContractError(f"{domain}: invalid operation name {name!r}")
    where = f"{domain}.{name}"
    # The direct tool name is "<domain>__<name>"; clients accept 64 characters.
    if len(where) + 1 > 64 or "__" in name:
        raise ContractError(f"{where}: the name is too long or contains a double underscore")
    if raw["effect"] not in EFFECTS:
        raise ContractError(f"{where}: effect must be one of {EFFECTS}")
    schema = raw["input_schema"]
    if not isinstance(schema, Mapping) or schema.get("type") != "object" or schema.get("additionalProperties") is not False:
        raise ContractError(f"{where}: input_schema must be an object schema with additionalProperties false")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as error:
        raise ContractError(f"{where}: invalid input_schema: {error.message}") from error
    if _names_dialect(schema):
        raise ContractError(f"{where}: input_schema must not name a $schema; it is JSON Schema 2020-12")
    return Operation(domain, name, _line(raw["summary"], f"{where}: summary", MAX_SUMMARY),
                     raw["effect"], schema, _Validator(schema))


def check_provider(domain: str, raw: Any) -> Provider:
    """Return a validated provider, or raise :class:`ContractError`."""

    if getattr(raw, "contract", None) != CONTRACT:
        raise ContractError(f"{domain}: provider contract is {getattr(raw, 'contract', None)!r}; this host needs {CONTRACT}")
    if not _NAME.match(domain) or "__" in domain or getattr(raw, "domain", None) != domain:
        raise ContractError(f"entry point {domain!r} and provider domain {getattr(raw, 'domain', None)!r} must match")
    guide = getattr(raw, "guide", None)
    if not isinstance(guide, str) or not guide.strip() or len(guide) > MAX_GUIDE:
        raise ContractError(f"{domain}: guide must be 1 to {MAX_GUIDE} characters")
    if not callable(getattr(raw, "open", None)):
        raise ContractError(f"{domain}: provider has no open(context)")
    operations: dict[str, Operation] = {}
    for item in raw.operations:
        made = _operation(domain, item)
        if made.name in operations:
            raise ContractError(f"{made.full_name}: declared twice")
        operations[made.name] = made
    if not operations:
        raise ContractError(f"{domain}: no operations")
    return Provider(domain, str(raw.version), _line(raw.summary, f"{domain}: summary", MAX_SUMMARY),
                    guide, operations, raw.open)


def load_factory(target: str) -> Callable[[], Any]:
    module, _, attribute = target.partition(":")
    if not module or not attribute:
        raise ValueError(f"provider target {target!r} must be 'module:callable'")
    return getattr(import_module(module), attribute)


def provider_points() -> list[Any]:
    """Installed entry points; one registered under both group names counts once."""

    points = list(entry_points(group=GROUP))
    known = {(point.name, point.value) for point in points}
    return points + [point for point in entry_points(group=OLD_GROUP) if (point.name, point.value) not in known]


def discover(domains: tuple[str, ...] | None = None, extra: Mapping[str, str] | None = None) -> dict[str, Callable[[], Any]]:
    """Map each domain to a loader.  Nothing is imported before the loader runs."""

    loaders: dict[str, Callable[[], Any]] = {}
    for point in provider_points():
        if point.name in loaders:
            def clash(name: str = point.name) -> Any:
                raise ContractError(f"more than one installed package provides the domain {name!r}")
            loaders[point.name] = clash
        else:
            loaders[point.name] = lambda point=point: point.load()()
    for name, target in (extra or {}).items():
        loaders[name] = lambda target=target: load_factory(target)()
    if domains is not None:
        missing = sorted(set(domains) - set(loaders))
        if missing:
            raise ValueError(f"no installed provider for {', '.join(missing)}; found: {', '.join(sorted(loaders)) or 'none'}")
        loaders = {name: loaders[name] for name in domains}
    return dict(sorted(loaders.items()))
