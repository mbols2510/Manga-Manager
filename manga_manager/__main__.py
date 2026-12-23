"""Entry point.

    python -m manga_manager                 # the dashboard and its scheduled jobs (what the container does)
    python -m manga_manager hash-password   # make a password hash for a dashboard account
"""
from __future__ import annotations

import argparse
import getpass
import sys

from . import __version__


def hash_password_command() -> int:
    from .app.security import hash_password
    password = getpass.getpass("Password: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
    if not password:
        print("No password given.", file=sys.stderr)
        return 2
    print(hash_password(password))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="manga_manager", description="Move Suwayomi downloads into Kavita.")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "serve-v4", "hash-password"])
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    if args.command == "hash-password":
        return hash_password_command()
    from .app.__main__ import serve          # "serve-v4" is the name older compose files pass
    return serve()


if __name__ == "__main__":
    sys.exit(main())
