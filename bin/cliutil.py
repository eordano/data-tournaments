"""One argparse builder for every subcommand CLI in bin/."""
from __future__ import annotations

import argparse
from collections.abc import Sequence


def subcommands(description: str | None, commands: Sequence[tuple], *,
                prog: str | None = None, dest: str = "cmd") -> argparse.ArgumentParser:
    """``commands`` entries are ``(name, flags)`` or ``(name, flags, help)``; a flag is
    ``"--x"`` (required), ``("--x", {argparse kwargs})``, or a callable that receives the
    subparser."""
    p = argparse.ArgumentParser(prog=prog, description=description)
    sub = p.add_subparsers(dest=dest, required=True)
    for name, flags, *rest in commands:
        sp = sub.add_parser(name, **({"help": rest[0]} if rest else {}))
        for flag in flags:
            if callable(flag):
                flag(sp)
                continue
            flag, kw = flag if isinstance(flag, tuple) else (flag, {"required": True})
            sp.add_argument(flag, **kw)
    return p
