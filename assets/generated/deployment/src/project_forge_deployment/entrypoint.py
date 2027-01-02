"""Top-level console entrypoint for Deployment Kit command groups.

Command groups are loaded lazily so an optional capability defect cannot prevent
unrelated Deployment Kit commands from starting.
"""

from __future__ import annotations

import sys


def access_main(argv: list[str]) -> int:
    from .access_cli import main

    return main(argv)


def core_main(argv: list[str]) -> int:
    from .cli import main

    return main(argv)


def environment_main(argv: list[str]) -> int:
    from .environment_cli import main

    return main(argv)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "access":
        return access_main(args[1:])
    if args and args[0] == "publish":
        from .publish_cli import main as publish_main
        return publish_main(args[1:])
    if args and args[0] == "environment":
        return environment_main(args[1:])
    if not args or args == ["--help"] or args == ["-h"]:
        print("Command group: access  Read-only strict SSH target-access diagnosis")
    print("Command group: publish  Private image publication and Compose updates")
    print("Command group: environment  Portable SSH target profiles and access onboarding")
    return core_main(args)
