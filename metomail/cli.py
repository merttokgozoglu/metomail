"""Command line: run the server, set the password, import mail, print an
account's access token."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import logging
import socket
import sys

from metomail import __version__
from metomail.settings import Settings, resolve_proxies

# Seconds a stop waits for open requests: what Docker gives a container (10)
# less a moment to close. Sending a large message can need them; cut short, it
# has left without its copy in Sent, and its sender sends it again.
GRACE = 8


def _serve(settings: Settings) -> int:
    import uvicorn

    from metomail.app import create_app

    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app = create_app(settings)

    class Server(uvicorn.Server):
        async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
            # Before uvicorn waits for open requests: an open page's stream
            # ends only when told.
            app.state.ctx.begin_stop()
            await super().shutdown(sockets)

    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        proxy_headers=True,
        forwarded_allow_ips=resolve_proxies(settings.trusted_proxies),
        access_log=False,
        timeout_graceful_shutdown=GRACE,
    )
    server = Server(config)
    with contextlib.suppress(KeyboardInterrupt):
        server.run()
    return 0 if server.started else 3  # as uvicorn.run does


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


def _import(settings: Settings, args: argparse.Namespace) -> int:
    """Import a Tuta export or a Maildir backup into an account. Returns 0 only
    when all of it is in: a script may delete the source after that."""
    import signal
    import threading
    from pathlib import Path

    from metomail import importer
    from metomail.accounts import AccountError, Accounts
    from metomail.maildir import write_notmuch_config
    from metomail.service import AccountService
    from metomail.store import Store

    root = Path(args.source).expanduser()
    try:
        source = importer.scan(root, args.kind)
    except importer.ImportError_ as exc:
        print(f"{importer.shown(str(root))}: {exc}", file=sys.stderr)
        return 1
    label = {"tuta": "Tuta export", "maildir": "Maildir backup"}[source.kind]
    where = importer.shown(str(root)) + (f", in {source.inside}" if source.inside else "")
    print(f"{where}: {label}, {source.messages} messages")
    for folder in source.folders:
        to = folder.role or f"folder {'/'.join(folder.parts)!r}"
        print(f"  {folder.label:<32} -> {to} ({len(folder.files)})")
    if args.dry_run:
        for line in source.left.notes():
            print(f"  {line}", file=sys.stderr)
        return 0 if source.complete else 4
    if bool(args.account) == bool(args.new_local):
        print("Name the account to import into: --account ID or --new-local EMAIL", file=sys.stderr)
        return 2
    settings.ensure_dirs()
    store = Store(settings.db_path)
    accounts = Accounts(store, settings)
    if args.new_local:
        try:
            account = accounts.create_local(args.new_local.strip(), (args.name or "").strip())
        except AccountError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"Created the local archive {account.id}")
    else:
        found = accounts.get(args.account)
        if found is None:
            known = ", ".join(a.id for a in accounts.all()) or "none yet"
            print(f"No account {args.account!r} (accounts: {known})", file=sys.stderr)
            return 1
        account = found
    write_notmuch_config(account, accounts)
    svc = AccountService(account, accounts, store)
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())  # finish the batch, then stop

    def progress(report: importer.Report) -> None:
        if sys.stderr.isatty():
            print(f"\r  {report.done}/{report.total}", end="", file=sys.stderr, flush=True)

    try:
        importer.check_ready(svc)
        report = importer.Importer(svc, source, root.name, stop, progress).run()
    except (importer.ImportError_, importer.ImportBusy) as exc:
        print(exc, file=sys.stderr)
        return 1
    if sys.stderr.isatty():
        print(file=sys.stderr)
    counts = [
        (report.imported, "imported"),
        (report.duplicates, "already there"),
        (report.skipped, "skipped"),
    ]
    more = [
        (report.gone, "of those deleted since"),
        (report.unreadable, "could not be read"),
        (report.failed, "could not be stored"),
        (report.unsettled, "still being written"),
    ]
    print(", ".join(f"{n} {what}" for n, what in counts + [m for m in more if m[0]]))
    for line in report.errors:
        print(f"  {line}", file=sys.stderr)
    if report.queued and report.imported:
        print(
            "They are queued for upload to the mail server, which starts with the account's "
            "next sync"
            + ("" if account.sync_enabled else " (sync is turned off for this account)")
            + ". Keep the source until Settings → Accounts → Import mail says that all of it "
            "is on the mail server."
        )
    if report.state != "done":
        reason = report.error or f"{report.total - report.done} messages were not looked at"
        print(f"Import {report.state}: {reason}", file=sys.stderr)
        return 1
    if not report.whole:
        print("Not all of the source is in the account: see above. Keep it.", file=sys.stderr)
        return 4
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
    imp = sub.add_parser(
        "import",
        help="import a Tuta export or a Maildir backup into an account",
        description="Import a Tuta export (folders of .eml files) or a Maildir backup. "
        "Into a local archive the messages are stored at once; into an IMAP account they "
        "are uploaded to its server by the running metomail. Importing again adds nothing "
        "twice.",
    )
    imp.add_argument("source", help="the export or backup folder")
    target = imp.add_mutually_exclusive_group()
    target.add_argument("--account", metavar="ID", help="an existing account")
    target.add_argument(
        "--new-local", metavar="EMAIL", help="create a local archive (no server) for this address"
    )
    imp.add_argument("--name", help="the name of a new local archive's owner")
    imp.add_argument("--kind", choices=["tuta", "maildir"], help="instead of detecting it")
    imp.add_argument("--dry-run", action="store_true", help="only show what would go where")
    args = parser.parse_args(argv)
    if args.command == "oauth-token":
        from metomail.oauth import print_token

        return print_token(args.account_dir)
    settings = Settings.from_env()
    if args.command == "set-password":
        return _set_password(settings)
    if args.command == "setup-code":
        return _setup_code(settings)
    if args.command == "import":
        return _import(settings, args)
    return _serve(settings)


if __name__ == "__main__":
    raise SystemExit(main())
