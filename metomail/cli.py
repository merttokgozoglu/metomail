"""Command line: run the server, set the password, print an account's access token."""

from __future__ import annotations

import argparse
import getpass
import logging
import sys

from metomail import __version__
from metomail.settings import Settings, resolve_proxies


def _serve(settings: Settings) -> int:
    import uvicorn

    from metomail.app import create_app

    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        proxy_headers=True,
        forwarded_allow_ips=resolve_proxies(settings.trusted_proxies),
        access_log=False,
    )
    return 0


def _set_password(settings: Settings) -> int:
    from metomail.auth import Auth
    from metomail.store import Store

    if sys.stdin.isatty():
        password = getpass.getpass("New password: ")
        if getpass.getpass("Repeat: ") != password:
            print("Passwords do not match.", file=sys.stderr)
            return 1
    else:
        password = sys.stdin.readline().rstrip("\n")
    settings.ensure_dirs()
    try:
        Auth(Store(settings.db_path)).set_password(password)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    print("Password changed. All existing sessions have been signed out.")
    return 0


def _setup_code(settings: Settings) -> int:
    """Print the one-time setup code, for installers and scripts."""
    from metomail.auth import Auth
    from metomail.store import Store

    settings.ensure_dirs()
    token = Auth(Store(settings.db_path)).setup_token()
    if token is None:
        print("metomail is already set up: sign in with its password.", file=sys.stderr)
        return 3
    print(token)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="metomail", description="Self-hosted webmail.")
    parser.add_argument("--version", action="version", version=f"metomail {__version__}")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the web server (default)")
    sub.add_parser("set-password", help="set the login password (reads stdin if not a TTY)")
    sub.add_parser("setup-code", help="print the one-time setup code (exit 3 if already set up)")
    token = sub.add_parser(
        "oauth-token",
        help="print a fresh OAuth access token for an account (mbsync's PassCmd)",
    )
    token.add_argument("account_dir", help="the account's directory, <data>/accounts/<id>")
    args = parser.parse_args(argv)
    if args.command == "oauth-token":
        from metomail.oauth import print_token

        return print_token(args.account_dir)
    settings = Settings.from_env()
    if args.command == "set-password":
        return _set_password(settings)
    if args.command == "setup-code":
        return _setup_code(settings)
    return _serve(settings)


if __name__ == "__main__":
    raise SystemExit(main())
