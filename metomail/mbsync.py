"""Generated mbsync configuration, and running mbsync.

mbsync (isync) does the heavy lifting: it mirrors IMAP folders into Maildir
in both directions, so a flag change or a file moved between local folders
reaches the server on the next run. metomail never edits mbsync's state; it
only writes its config file and reads its progress output.

Each account gets two channels run in order, so the folders a person looks at
first (Inbox, Sent, Drafts) arrive before a large archive does.
"""

from __future__ import annotations

import functools
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import metomail
from metomail.accounts import Account, Accounts

_SAFE_PATH = re.compile(r'^[^"\\\n\r]+$')

# Roles synced first. Under the allmail topology only these and All Mail are
# synced at all: every other Gmail folder is a label, imported separately.
PRIORITY_ROLES = ("inbox", "sent", "drafts")
ALLMAIL_ROLES = ("sent", "drafts", "trash", "spam", "all")

# Present in a Gmail account's mail dir while its first download runs: All
# Mail arrives oldest first, so INBOX is mirrored as well until it has caught
# up (see gmail.retire_inbox_mirror).
FIRST_DOWNLOAD = ".metomail-first-download"


def first_download(mail_dir: Path) -> bool:
    return (mail_dir / FIRST_DOWNLOAD).exists()


@functools.lru_cache(maxsize=1)
def version() -> tuple[int, int]:
    """The installed isync version, e.g. (1, 5); (0, 0) if unknown."""
    try:
        out = subprocess.run(["mbsync", "--version"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return (0, 0)
    m = re.search(r"(\d+)\.(\d+)", out.stdout + out.stderr)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def tls_keyword() -> str:
    """isync 1.5 renamed SSLType to TLSType; 1.4 (still common) knows only the old name."""
    return "TLSType" if version() >= (1, 5) else "SSLType"


def _quote(value: str) -> str:
    if not _SAFE_PATH.match(value):
        raise ValueError(f"Unsupported character in {value!r}")
    return f'"{value}"'


def _pattern(folder: str) -> str:
    # mbsync patterns treat * and % as wildcards; a literal folder name with
    # either would need escaping that mbsync does not offer.
    return _quote(folder)


def local_folder(account: Account, server_name: str) -> str:
    """The Maildir folder (relative to the account's mail dir) for a server folder."""
    if server_name.upper() == "INBOX":
        return "INBOX"
    sep = account.separator or "/"
    return server_name.replace(sep, "/") if sep != "/" else server_name


def server_folder(account: Account, local: str) -> str:
    """The server folder for a Maildir folder name; inverse of local_folder."""
    if local.upper() == "INBOX":
        return "INBOX"
    sep = account.separator or "/"
    return local.replace("/", sep) if sep != "/" else local


def far_uid(folder_dir: Path, near_uid: int) -> tuple[int, int] | None:
    """(server UIDVALIDITY, server UID) of the file mbsync stored as ``near_uid``
    in the local folder ``folder_dir``, from its sync state; None if unknown.

    The state file lists "<far UID> <near UID> <flags>" per message, after a
    header that names the far side's UIDVALIDITY.
    """
    validity = 0
    try:
        with open(folder_dir / ".mbsyncstate", errors="replace") as f:
            for line in f:
                fields = line.split()
                if len(fields) >= 2 and fields[0] == "FarUidValidity" and fields[1].isdigit():
                    validity = int(fields[1])
                elif (
                    len(fields) >= 2
                    and fields[0].isdigit()
                    and fields[1].isdigit()
                    and int(fields[1]) == near_uid
                ):
                    return (validity, int(fields[0])) if validity else None
    except OSError:
        return None
    return None


def channels(account: Account, first_download: bool = False) -> list[tuple[str, list[str]]]:
    """(channel name, mbsync patterns) in sync order, already quoted."""
    roles = account.roles
    if account.topology == "allmail":
        # Gmail's Inbox is a label: every inbox message is already in All Mail,
        # and mirroring INBOX as a folder would download it twice. Inbox state
        # comes from X-GM-LABELS instead (metomail/gmail.py), except during a
        # first download, when INBOX goes first so the inbox shows up at once.
        first = ["INBOX"] if first_download else []
        first += [roles[r] for r in ("sent", "drafts") if roles.get(r)]
        rest = [roles[r] for r in ALLMAIL_ROLES if roles.get(r) and roles[r] not in first]
        return [
            (f"{account.id}-priority", [_pattern(f) for f in first]),
            (f"{account.id}-rest", [_pattern(f) for f in rest]),
        ]
    first = [roles[r] for r in PRIORITY_ROLES if roles.get(r)]
    # Virtual views (\All, \Flagged, \Important) duplicate real folders.
    virtual = [roles[r] for r in ("all", "flagged", "important") if roles.get(r)]
    return [
        (f"{account.id}-priority", [_pattern(f) for f in first]),
        (f"{account.id}-rest", ["*", *(f"!{_pattern(f)}" for f in first + virtual)]),
    ]


def pass_cmd(account: Account, accounts: Accounts) -> str:
    """The shell command mbsync runs to get the account's password or token."""
    if account.auth == "oauth":
        # A fresh access token, refreshed under the same lock the sync worker
        # uses. PYTHONPATH makes this work from a source checkout as well.
        root = os.path.dirname(os.path.dirname(os.path.abspath(metomail.__file__)))
        command = shlex.join(
            [sys.executable, "-m", "metomail", "oauth-token", str(accounts.dir(account.id))]
        )
        return f"PYTHONPATH={shlex.quote(root)} {command}"
    return "cat " + shlex.quote(str(accounts.password_file(account.id, "imap")))


def render(account: Account, accounts: Accounts, pipeline_depth: int = 10) -> str:
    imap = account.server  # a local archive has no server, and no mbsync
    mail_dir = accounts.mail_dir(account.id)
    tls = {"ssl": "IMAPS", "starttls": "STARTTLS", "none": "None"}[imap.security]
    name = account.id
    lines = [
        "# Generated by metomail. Edits are overwritten.",
        f"IMAPAccount {name}",
        f"Host {imap.host}",
        f"Port {imap.port}",
        f"User {_quote(imap.username)}",
        f"PassCmd {_quote(pass_cmd(account, accounts))}",
        f"{tls_keyword()} {tls}",
    ]
    if account.auth == "oauth":
        # Needs Cyrus SASL's XOAUTH2 plugin (Debian/Ubuntu:
        # libsasl2-modules-kdexoauth2); mbsync says so if it is missing.
        lines.append("AuthMechs XOAUTH2")
    else:
        # Always name the mechanism. Unnamed, isync picks the best one the
        # server offers that SASL supports: with the XOAUTH2 plugin installed
        # that is XOAUTH2 on Gmail, and the app password went out as a token
        # and was refused (live, 2026-12-07). Over an unencrypted link mbsync
        # also refuses to send a password without it (local test servers).
        lines.append("AuthMechs LOGIN")
    lines += [
        f"PipelineDepth {max(1, int(pipeline_depth))}",
        "Timeout 120",
        "",
        f"IMAPStore {name}-remote",
        f"Account {name}",
        "",
        f"MaildirStore {name}-local",
        "SubFolders Verbatim",
        f"Path {_quote(str(mail_dir) + '/')}",
        f"Inbox {_quote(str(mail_dir / 'INBOX'))}",
        "",
    ]
    group = []
    for channel, patterns in channels(account, first_download(mail_dir)):
        if not patterns:
            continue
        lines += [
            f"Channel {channel}",
            f"Far :{name}-remote:",
            f"Near :{name}-local:",
            f"Patterns {' '.join(patterns)}",
            "Create Both",
            # Only the local side: metomail makes its own deletions on the
            # server (WriteClient), and an expunge there would also take every
            # message another client merely flagged \Deleted, for good.
            "Expunge Near",
            "CopyArrivalDate yes",
            "SyncState *",
            "",
        ]
        group.append(channel)
    lines += [f"Group {name}", *[f"Channel {c}" for c in group], ""]
    return "\n".join(lines)


def write_config(account: Account, accounts: Accounts, pipeline_depth: int = 10) -> Path:
    path = accounts.mbsyncrc(account.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = render(account, accounts, pipeline_depth)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(content)
    os.replace(tmp, path)
    return path


# --- running -----------------------------------------------------------------


@dataclass
class Event:
    # channel | folder | far_count | pulled | rate_limit | auth_error | credential_error
    # | sasl_missing | connect_error | error | line
    kind: str
    value: str = ""
    count: int = 0


_RATE_LIMIT = re.compile(r"OVERQUOTA|throttl|Too many|exceeded|bandwidth limit", re.IGNORECASE)
# isync with the XOAUTH2 plugin reports a refused token as "IMAP wants more
# steps despite successful SASL authentication" and then aborts (measured with
# isync 1.5.1 against Dovecot, 2026-12-07). A PassCmd that cannot produce a
# credential makes it skip the account: `metomail oauth-token` exits 2 when
# the grant is gone, 1 for anything else (Google unreachable, a missing file).
_AUTH = re.compile(
    r"LOGIN failed|AUTHENTICATIONFAILED|authentication failed|Invalid credentials"
    r"|wants more steps despite successful SASL|PassCmd exited with status 2\b",
    re.IGNORECASE,
)
_CREDENTIAL = re.compile(r"PassCmd exited")
_SASL_MISSING = re.compile(r"SASL mechanism\(s\) not available")


_CONNECT = re.compile(
    r"^(?:Error: Cannot resolve server|Cannot connect to|No working address found|Socket error)"
)
# mbsync's own reports. Everything else it prints carries names (folders, the
# account, paths) that users and servers choose: "Opening far side box Budget
# exceeded..." is not a rate limit (robustness audit, 2026-12-07).
_REPORT = re.compile(
    r"^(?:IMAP error|Error|Socket error|\*\*\* IMAP ALERT \*\*\*|Cannot connect to"
    r"|No working address found|Skipping account|(?:\* )?(?:NO|BAD|BYE)\b)"
)
# The failing command is quoted in the report and may name a folder; only the
# server's answer after the last "returned an error:" is classified.
_COMMAND_ERROR = re.compile(r"^IMAP command .* returned an error:\s*(.*)$")


def _report(line: str) -> str | None:
    """The part of an mbsync error report to classify; None for any other line."""
    m = _COMMAND_ERROR.match(line)
    if m:
        return m.group(1)
    return line if _REPORT.match(line) else None


def parse_line(line: str) -> Event:
    report = _report(line)
    if report is not None:
        if _AUTH.search(report):
            return Event("auth_error", line)
        if _CREDENTIAL.search(report):
            return Event("credential_error", line)
        if _SASL_MISSING.search(report):
            return Event("sasl_missing", line)
        if _RATE_LIMIT.search(report):
            return Event("rate_limit", line)
        if _CONNECT.match(line):
            return Event("connect_error", line)
        return Event("error", line)
    m = re.match(r"^Channel\s+(\S+)", line)
    if m:
        return Event("channel", m.group(1))
    m = re.search(r"Opening far side box (.+?)\.\.\.", line)
    if m:
        return Event("folder", m.group(1))
    m = re.search(r"far side:\s*(\d+)\s+messages?", line)
    if m:
        return Event("far_count", count=int(m.group(1)))
    m = re.search(r"Near:\s*\+(\d+)", line)
    if m:
        return Event("pulled", count=int(m.group(1)))
    return Event("line", line)


def run(
    config: Path,
    group: str,
    on_event: Callable[[Event], None],
    timeout: int = 6 * 3600,
    ops: tuple[str, ...] = (),
    on_start: Callable[[subprocess.Popen[str]], None] | None = None,
) -> int:
    """Run ``mbsync -V [ops] <group>``, reporting parsed events.

    ``ops`` restricts what mbsync does (e.g. ``("--push", "--new")`` uploads
    new messages and nothing else). ``on_start`` receives the process, so a
    caller can stop it. Returns the exit code.
    """
    proc = subprocess.Popen(
        ["mbsync", "-V", *ops, "-c", str(config), group],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    if on_start:
        on_start(proc)
    try:
        if proc.stdout is None:
            raise OSError("mbsync produced no output stream")
        for raw in _lines(proc.stdout):
            line = raw.strip()
            if line:
                on_event(parse_line(line))
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise
    finally:
        if proc.poll() is None:
            proc.kill()


def _lines(stream: object) -> Iterator[str]:
    yield from stream  # type: ignore[misc]
