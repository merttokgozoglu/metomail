"""Generated mbsync configuration, and running mbsync.

mbsync (isync) does the heavy lifting: it mirrors IMAP folders into Maildir
in both directions, so a flag change or a file moved between local folders
reaches the server on the next run. metomail writes its config file and reads
its progress output. Of mbsync's state it changes two things: the broken end
that a crash left in a journal (mbsync_journal.py), and what is no longer true
of a folder that was made again on the server (mbsync_state.py).

Each account gets two channels run in order, so the folders a person looks at
first (Inbox, Sent, Drafts) arrive before a large archive does.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from pathlib import Path

import metomail
from metomail.accounts import Account, Accounts
from metomail.imap import decode_mutf7, encode_mutf7
from metomail.relay import SAYS

_SAFE_PATH = re.compile(r'^[^"\\\n\r]+$')

# Roles synced first. Under the allmail topology only these and All Mail are
# synced at all: every other Gmail folder is a label, imported separately.
PRIORITY_ROLES = ("inbox", "sent", "drafts")
ALLMAIL_ROLES = ("sent", "drafts", "trash", "spam", "all")

# Present in a Gmail account's mail dir while its first download runs: All
# Mail arrives oldest first, so INBOX is mirrored as well until it has caught
# up (see gmail.retire_inbox_mirror).
FIRST_DOWNLOAD = ".metomail-first-download"
STATE = ".mbsyncstate"  # mbsync's, in every folder it synced


def first_download(mail_dir: Path) -> bool:
    return (mail_dir / FIRST_DOWNLOAD).exists()


# Set while an account's mail comes down for the first time: mail is then
# indexed as it arrives (sync.AccountWorker._run_indexing), and nothing is
# imported yet. Holds the number of failed syncs so far, or OVER while Gmail's
# own FIRST_DOWNLOAD outlives it.
DOWNLOADING = ".metomail-downloading"
OVER = -2
OVER_141 = -1  # as 1.4.1 wrote it, also for a Gmail account whose All Mail it did not find


def read_marker(marker: Path) -> int:
    """Failed syncs so far, or OVER; 0 for a new or unreadable marker."""
    try:
        return int(marker.read_text())
    except (OSError, ValueError):
        return 0


def has_synced(account: Account, mail_dir: Path) -> bool:
    """Whether the account's first download is over: its index then knows what
    the server has."""
    marker = mail_dir / DOWNLOADING
    if marker.exists():
        return read_marker(marker) < 0 and has_state(account, mail_dir)
    if first_download(mail_dir):
        return False
    return has_state(account, mail_dir)


_BOX = re.compile(r"\b(?:far|near) side box (.+?)(?: \(at UID \d+\))?(?:: | cannot be opened)")
# The first as isync 1.4 and 1.5 say it, where the messages with one number are
# not the same; the others when too few of them are left to tell.
_ANEW = re.compile(
    r"^Error: channel \S+, far side box (.+?)(?: \(at UID \d+\))?: (?:"
    r"UIDVALIDITY genuinely changed(?: \(at UID \d+\))?"
    r"|Unable to recover from UIDVALIDITY change"
    r"|Unable to recover from both-sided UIDVALIDITY change, as .*)\.$"
)


def failed_folder(error: str) -> str | None:
    """The local folder an mbsync error is about: one that no longer matches
    the server's. None when it says nothing of one."""
    found = _ANEW.match(error) or _BOX.search(error)
    return found[1] if found else None


def made_anew(error: str) -> str | None:
    """The local folder that mbsync refuses because the server's is another one
    by now, deleted and made again or moved; None for any other error."""
    found = _ANEW.match(error)
    return found[1] if found else None


def refused_folder(error: str, mail_dir: Path) -> str | None:
    """The local folder that did not sync, by an mbsync error: as
    `failed_folder`, or the one whose sync state it names by its path."""
    _, _, path = error.partition(f"{mail_dir}/")
    folder = path.rpartition(f"/{STATE}")[0] or failed_folder(error)
    return folder if folder and (mail_dir / folder).is_dir() else None


def state_changed(folder_dir: Path) -> float:
    """When mbsync last wrote down something about a folder; 0 if it never did."""
    times = []
    for name in (STATE, f"{STATE}.journal"):
        with contextlib.suppress(OSError):
            times.append((folder_dir / name).stat().st_mtime)
    return max(times, default=0)


def has_mail(mail_dir: Path) -> bool:
    """Whether any message is on disk, in the index or not."""
    return any(True for sub in ("new", "cur") for _ in mail_dir.rglob(f"{sub}/*"))


def has_state(account: Account, mail_dir: Path) -> bool:
    """Whether mbsync has run for the account's main folder."""
    main = [account.roles.get(r) for r in ("inbox", "all")]
    return any((mail_dir / local_folder(account, f) / STATE).exists() for f in main if f)


def all_mail_synced(account: Account, mail_dir: Path) -> bool:
    """Whether mbsync has begun on a Gmail account's All Mail."""
    all_mail = account.roles.get("all")
    return bool(all_mail) and (mail_dir / local_folder(account, all_mail or "") / STATE).exists()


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


def _pattern(account: Account, folder: str) -> str:
    # mbsync patterns treat * and % as wildcards; a literal folder name with
    # either would need escaping that mbsync does not offer. They are matched
    # against the names as on disk: no prefix, "/" between folders.
    return _quote(local_folder(account, folder))


# isync 1.5 decodes the names of server folders (modified UTF-7, RFC 3501
# §5.1.3): "G&APY-nderilmi&AV8-" is "Gönderilmiş" on disk and in its patterns.
# Before, the server's spelling went for both.
def _from_server(name: str) -> str:
    return decode_mutf7(name) if version() >= (1, 5) else name


def _to_server(name: str) -> str:
    return encode_mutf7(name) if version() >= (1, 5) else name


def local_folder(account: Account, server_name: str) -> str:
    """The Maildir folder (relative to the account's mail dir) for a server folder.

    A local archive has no server: its folders have one name, whatever the
    installed mbsync makes of a server's."""
    if account.local:
        return server_name
    if server_name.upper() == "INBOX":
        return "INBOX"
    prefix = account.prefix or ""
    if prefix and server_name.upper().startswith(prefix.upper()):
        # isync leaves out the prefix of the user's namespace: "INBOX.Sent" of
        # Courier and cPanel is "Sent" on disk.
        server_name = server_name[len(prefix) :]
    sep = account.separator or "/"
    return _from_server(server_name.replace(sep, "/") if sep != "/" else server_name)


def server_folder(account: Account, local: str) -> str:
    """The server folder for a Maildir folder name; inverse of local_folder."""
    if account.local:
        return local
    if local.upper() == "INBOX":
        return "INBOX"
    sep = account.separator or "/"
    name = _to_server(local)
    return (account.prefix or "") + (name.replace("/", sep) if sep != "/" else name)


def nested_under_inbox(account: Account) -> bool:
    """Whether a new folder has to be made below INBOX, on disk too: on servers
    that keep every folder there and have no namespace that says so."""
    top = "INBOX" + (account.separator or "/")
    return not account.prefix and any(
        r != "inbox" and f.upper().startswith(top) for r, f in account.roles.items()
    )


def local_part(name: str) -> str:
    """One part of a Maildir folder's name, for a server folder called ``name``."""
    return name if version() >= (1, 5) else encode_mutf7(name)


def display_name(account: Account, local: str) -> str:
    """A Maildir folder's name as its owner reads it."""
    return local if account.local or version() >= (1, 5) else decode_mutf7(local)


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


def numbers(folder_dir: Path, validity: int) -> Iterator[tuple[int, int]]:
    """(server UID, near UID) of every message in a local folder, from mbsync's
    sync state. Nothing if that cannot be read, or if its numbers are those of
    another UIDVALIDITY than the server's: they are other messages' by now."""
    known = False
    try:
        with open(folder_dir / STATE, "rb") as f:
            for line in f:
                fields = line.split(None, 2)
                if len(fields) < 2 or not fields[1].isdigit():
                    continue
                if fields[0] == b"FarUidValidity":
                    known = int(fields[1]) == validity
                elif fields[0].isdigit() and int(fields[0]) and known:
                    yield int(fields[0]), int(fields[1])
    except OSError:
        return


def newcomers(account: Account, mail_dir: Path) -> list[str]:
    """Sent and Drafts of a Gmail account that never synced though All Mail
    did: 1.4.1 did not find those whose names are not plain ASCII ("Messages
    envoyés"). They wait for All Mail, or no new mail showed until years of
    sent mail had come down."""
    if account.topology != "allmail" or not all_mail_synced(account, mail_dir):
        return []
    folders = [account.roles[r] for r in ("sent", "drafts") if account.roles.get(r)]
    return [f for f in folders if not (mail_dir / local_folder(account, f) / STATE).exists()]


def channels(
    account: Account,
    first_download: bool = False,
    mail_dir: Path | None = None,
    without: Collection[str] = (),
) -> list[tuple[str, list[str]]]:
    """(channel name, mbsync patterns) in sync order, already quoted, for all
    folders but those ``without``."""
    roles = {r: f for r, f in account.roles.items() if f not in without}
    if account.topology == "allmail":
        # Gmail's Inbox is a label: every inbox message is already in All Mail,
        # and mirroring INBOX as a folder would download it twice. Inbox state
        # comes from X-GM-LABELS instead (metomail/gmail.py), except during a
        # first download, when INBOX goes first so the inbox shows up at once.
        first = ["INBOX"] if first_download else []
        first += [roles[r] for r in ("sent", "drafts") if roles.get(r)]
        rest = [roles[r] for r in ALLMAIL_ROLES if roles.get(r) and roles[r] not in first]
        return [
            (f"{account.id}-priority", [_pattern(account, f) for f in first]),
            (f"{account.id}-rest", [_pattern(account, f) for f in rest]),
        ]
    first = [roles[r] for r in PRIORITY_ROLES if roles.get(r)]
    # Virtual views (\All, \Flagged, \Important) duplicate real folders.
    virtual = [roles[r] for r in ("all", "flagged", "important") if roles.get(r)]
    if mail_dir:
        # One that was synced all the same (before 1.4.2, when its name did not
        # match) goes on, or its copies here would stay as they are for good.
        synced = [f for f in virtual if (mail_dir / local_folder(account, f) / STATE).exists()]
        virtual = [f for f in virtual if f not in synced]
    return [
        (f"{account.id}-priority", [_pattern(account, f) for f in first]),
        (f"{account.id}-rest", ["*", *(f"!{_pattern(account, f)}" for f in first + virtual)]),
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


def tunnel_cmd(account: Account, accounts: Accounts, asked: float) -> str:
    """The shell command mbsync runs instead of connecting to the server."""
    server = account.server
    root = os.path.dirname(os.path.dirname(os.path.abspath(metomail.__file__)))
    command = shlex.join(
        [
            sys.executable,
            "-m",
            "metomail.relay",
            server.host,
            str(server.port),
            server.security,
            str(accounts.lists_dir(account.id)),
            server_id(account),
            repr(asked),
        ]
    )
    return f"PYTHONPATH={shlex.quote(root)} exec {command}"


def server_id(account: Account) -> str:
    """Whose mail on which server: lists of another one are of no use. A
    digest, for a user name can have any character."""
    server = account.server
    said = f"{server.username} {server.host} {server.port}"
    return hashlib.sha256(said.encode()).hexdigest()[:24]


def render(
    account: Account,
    accounts: Accounts,
    pipeline_depth: int = 10,
    without: Collection[str] = (),
    asked: float | None = None,
) -> str:
    """``asked``: through the relay, with the lists asked for since then."""
    imap = account.server  # a local archive has no server, and no mbsync
    mail_dir = accounts.mail_dir(account.id)
    tls = {"ssl": "IMAPS", "starttls": "STARTTLS", "none": "None"}[imap.security]
    name = account.id
    lines = [
        "# Generated by metomail. Edits are overwritten.",
        f"IMAPAccount {name}",
        *(
            # relay.py connects, and encrypts; to mbsync it is a pipe.
            [f"Tunnel {_quote(tunnel_cmd(account, accounts, asked))}"]
            if asked is not None
            else [f"Host {imap.host}", f"Port {imap.port}"]
        ),
        f"User {_quote(imap.username)}",
        f"PassCmd {_quote(pass_cmd(account, accounts))}",
        f"{tls_keyword()} {tls if asked is None else 'None'}",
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
    for channel, patterns in channels(account, first_download(mail_dir), mail_dir, without):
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


def write_config(
    account: Account,
    accounts: Accounts,
    pipeline_depth: int = 10,
    without: Collection[str] = (),
    asked: float | None = None,
) -> Path:
    path = accounts.mbsyncrc(account.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = render(account, accounts, pipeline_depth, without, asked)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)
    return path


# --- running -----------------------------------------------------------------


@dataclass
class Event:
    # channel | folder | listing | far_count | near_count | pulling | pulled | rate_limit
    # | auth_error | credential_error | sasl_missing | connect_error | config_error | error
    # | relay | line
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
# All that mbsync says when it cannot open its config file; it then exits with 1,
# as it does when one folder of many failed.
_CONFIG = re.compile(r"^Cannot open config file '.*': (.+)$")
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
    if line.startswith(SAYS):
        return Event("relay", line.removeprefix(SAYS))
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
    m = _CONFIG.match(line)
    if m:
        return Event("config_error", m.group(1))
    m = re.match(r"^Channel\s+(\S+)", line)
    if m:
        return Event("channel", m.group(1))
    m = re.search(r"Opening far side box (.+?)\.\.\.", line)
    if m:
        return Event("folder", m.group(1))
    if line == "Loading far side box...":
        return Event("listing")
    m = re.search(r"(far|near) side:\s*(\d+)\s+messages?", line)
    if m:
        return Event(f"{m.group(1)}_count", count=int(m.group(2)))
    if line == "Synchronizing...":
        return Event("pulling")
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


def count_messages(folder: Path) -> int:
    """Messages in a Maildir folder, straight from the disk: the index counts a
    message in two folders once (Gmail's INBOX and All Mail)."""
    n = 0
    for sub in ("cur", "new"):
        with contextlib.suppress(OSError), os.scandir(folder / sub) as files:
            n += sum(1 for _ in files)
    return n


def bytes_read(pid: int) -> int | None:
    """Bytes a running process has read so far, from the network and from disk.
    None where the system does not tell (Linux does), or once it has ended."""
    try:
        with open(f"/proc/{pid}/io") as f:
            return int(f.readline().removeprefix("rchar:"))
    except (OSError, ValueError):
        return None


def _lines(stream: object) -> Iterator[str]:
    yield from stream  # type: ignore[misc]
