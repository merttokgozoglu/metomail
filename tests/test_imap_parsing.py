from __future__ import annotations

import pytest

from metomail.imap import (
    Folder,
    _chunks,
    decode_mutf7,
    encode_mutf7,
    parse_list,
    resolve_roles,
)


@pytest.mark.parametrize(
    ("encoded", "decoded"),
    [
        ("INBOX", "INBOX"),
        ("&-", "&"),
        ("Tom &- Jerry", "Tom & Jerry"),
        ("[Gmail]/G&APY-nderilmi&AV8- Postalar", "[Gmail]/Gönderilmiş Postalar"),
        ("&ZeVnLIqe-", "日本語"),
        ("Entw&APw-rfe", "Entwürfe"),
    ],
)
def test_modified_utf7(encoded: str, decoded: str) -> None:
    assert decode_mutf7(encoded) == decoded
    assert encode_mutf7(decoded) == encoded


def test_parse_list_handles_quotes_literals_and_nil() -> None:
    data = [
        b'(\\HasNoChildren) "/" INBOX',
        b'(\\HasNoChildren \\Sent) "/" "Sent Items"',
        b'(\\Noselect \\HasChildren) "/" "[Gmail]"',
        (b'(\\HasNoChildren) "/" {15}', b"Cloud Providers"),
        b'(\\HasNoChildren) NIL "Flat"',
        b'(\\HasNoChildren \\Junk) "." "INBOX.Spam"',
    ]
    folders, sep = parse_list(data)
    assert [f.name for f in folders] == [
        "INBOX",
        "Sent Items",
        "[Gmail]",
        "Cloud Providers",
        "Flat",
        "INBOX.Spam",
    ]
    assert sep == "/"
    assert not folders[2].selectable


def _folders(*items: tuple[str, str]) -> list[Folder]:
    return [Folder(name=n, display=decode_mutf7(n), flags=f.lower().split()) for n, f in items]


def test_special_use_roles_folders_topology() -> None:
    folders = _folders(
        ("INBOX", ""),
        ("Sent", "\\Sent"),
        ("Drafts", "\\Drafts"),
        ("Trash", "\\Trash"),
        ("Junk", "\\Junk"),
        ("Archive", "\\Archive"),
        ("Projects", ""),
    )
    roles, topology, provider = resolve_roles(folders, "/", ["IMAP4rev1"])
    assert roles == {
        "inbox": "INBOX",
        "sent": "Sent",
        "drafts": "Drafts",
        "trash": "Trash",
        "spam": "Junk",
        "archive": "Archive",
    }
    assert (topology, provider) == ("folders", "generic")


def test_gmail_is_allmail_topology() -> None:
    folders = _folders(
        ("INBOX", ""),
        ("[Gmail]", "\\Noselect"),
        ("[Gmail]/All Mail", "\\All"),
        ("[Gmail]/Sent Mail", "\\Sent"),
        ("[Gmail]/Trash", "\\Trash"),
        ("[Gmail]/Spam", "\\Junk"),
        ("[Gmail]/Starred", "\\Flagged"),
        ("Work", ""),
    )
    roles, topology, provider = resolve_roles(folders, "/", ["IMAP4rev1", "X-GM-EXT-1"])
    assert topology == "allmail" and provider == "gmail"
    assert roles["all"] == "[Gmail]/All Mail"
    assert "archive" not in roles


def test_localised_gmail_without_special_use() -> None:
    folders = _folders(("INBOX", ""), ("[Gmail]/T&APw-m Postalar", ""))
    roles, topology, _ = resolve_roles(folders, "/", ["X-GM-EXT-1"])
    assert roles["all"] == "[Gmail]/T&APw-m Postalar"
    assert topology == "allmail"


def test_name_fallback_for_servers_without_special_use() -> None:
    folders = _folders(
        ("INBOX", ""),
        ("INBOX.Sent Messages", ""),
        ("INBOX.Deleted Items", ""),
        ("INBOX.Junk E-mail", ""),
        ("INBOX.Gönderilmiş Öğeler", ""),
    )
    roles, _, _ = resolve_roles(folders, ".", [])
    assert roles["sent"] == "INBOX.Sent Messages"
    assert roles["trash"] == "INBOX.Deleted Items"
    assert roles["spam"] == "INBOX.Junk E-mail"


def test_special_use_beats_names() -> None:
    folders = _folders(("INBOX", ""), ("Sent", ""), ("Outbox Copy", "\\Sent"))
    roles, _, _ = resolve_roles(folders, "/", [])
    assert roles["sent"] == "Outbox Copy"


def test_virtual_all_folder_on_a_non_gmail_server_is_not_allmail() -> None:
    # Dovecot can expose a virtual "All" folder flagged \\All. Treating it like
    # Gmail's All Mail would make archive delete the INBOX copy for good.
    folders = _folders(
        ("INBOX", ""), ("Archive", "\\Archive"), ("Virtual/All", "\\All"), ("Projects", "")
    )
    roles, topology, provider = resolve_roles(folders, "/", ["IMAP4rev1"])
    assert topology == "folders" and provider == "generic"
    assert roles["all"] == "Virtual/All"


def test_login_failure_keeps_what_the_server_said() -> None:
    import imaplib

    from metomail.imap import server_text

    exc = imaplib.IMAP4.error(b"[ALERT] Application-specific password required: https://x/y")
    assert server_text(exc) == "[ALERT] Application-specific password required: https://x/y"
    assert server_text(
        imaplib.IMAP4.error("b'[AUTHENTICATIONFAILED] Invalid\\r\\ncredentials'")
    ) == ("[AUTHENTICATIONFAILED] Invalid\\r\\ncredentials")
    assert (
        server_text(imaplib.IMAP4.error("x\x00\x1b[31my" + "z" * 500))
        == ("x [31my" + "z" * 500)[:200]
    )


def test_uid_sets_are_split_for_long_command_lines() -> None:
    uids = [str(n) for n in range(1, 1002)]
    parts = list(_chunks(uids))
    assert [p.count(",") + 1 for p in parts] == [500, 500, 1]
    assert ",".join(parts).split(",") == uids
    assert list(_chunks([])) == []


@pytest.mark.parametrize(
    ("answer", "prefix"),
    [
        (b'(("INBOX." ".")) NIL NIL', "INBOX."),
        (b'(("" "/")) NIL NIL', ""),
        (b'(("INBOX/" "/")("Archive/" "/")) (("user/" "/")) NIL', "INBOX/"),
        (b"NIL NIL NIL", ""),
        (None, ""),
    ],
)
def test_the_prefix_of_the_users_own_folders(answer: bytes | None, prefix: str) -> None:
    from metomail.imap import _prefix

    class Conn:
        capabilities = ("IMAP4REV1", "NAMESPACE") if answer else ("IMAP4REV1",)

        def namespace(self) -> tuple[str, list[bytes | None]]:
            return "OK", [answer]

    assert _prefix(Conn()) == prefix  # type: ignore[arg-type]
