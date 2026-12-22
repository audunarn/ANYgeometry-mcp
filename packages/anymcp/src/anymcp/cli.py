"""Command line: ``anymcp serve | list | check``."""

from __future__ import annotations

import argparse
import logging
import sys

from .contract import discover
from .host import MAX_RESULT_BYTES, Host
from .paths import Roots


def _pairs(values: list[str]) -> dict[str, str]:
    made = {}
    for value in values:
        name, separator, target = value.partition("=")
        if not separator:
            raise ValueError("--provider must be DOMAIN=module:callable")
        made[name] = target
    return made


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="anymcp", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (("serve", "run the MCP server on stdin/stdout"), ("list", "list the installed domains"),
                       ("check", "check providers against the contract")):
        sub = commands.add_parser(name, help=text)
        sub.add_argument("--domains", help="comma-separated domains; default: all installed")
        sub.add_argument("--provider", action="append", default=[], metavar="DOMAIN=module:callable",
                         help="use a provider that is not installed as an entry point (development)")
        if name == "serve":
            sub.add_argument("--root", action="append", default=[], help="folder whose files may be read; repeat for more")
            sub.add_argument("--allow-write", action="store_true", help="also allow writing files under --root")
            sub.add_argument("--tools", choices=("compact", "direct"), default="compact",
                             help="compact: four tools with discovery; direct: one tool per operation")
            sub.add_argument("--max-result-bytes", type=int, default=MAX_RESULT_BYTES)
    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    try:
        extra = _pairs(args.provider)
        domains = tuple(item for item in args.domains.split(",") if item) if args.domains else None
        loaders = discover(domains, extra)
        if args.command == "serve" and args.allow_write and not args.root:
            raise ValueError("--allow-write needs --root")
        roots = Roots(tuple(getattr(args, "root", ())), allow_write=getattr(args, "allow_write", False))
    except (ValueError, OSError) as error:
        parser.error(str(error))
    if args.command == "serve":
        from .server import serve

        serve(Host(loaders, roots, max_result_bytes=args.max_result_bytes), args.tools)
        return 0
    if args.command == "list":
        for item in Host(loaders, roots).find()["domains"]:
            print(f"{item['domain']}: {item.get('summary') or 'UNAVAILABLE ' + item['unavailable']}")
        return 0
    from importlib.metadata import entry_points

    from .check import check_target
    from .contract import GROUP

    targets = {point.name: point.value for point in entry_points(group=GROUP)} | extra
    failed = False
    for domain in loaders:
        try:
            loaders[domain]()
            problems = check_target(domain, targets[domain])
        except Exception as error:
            problems = [f"{type(error).__name__}: {error}"]
        failed |= bool(problems)
        print(f"{domain}: {'ok' if not problems else 'FAILED'}")
        for problem in problems:
            print(f"  - {problem}")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
