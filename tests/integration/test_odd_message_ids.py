"""Server changes reach the server for messages their Message-ID cannot find.

From the robustness audit (2026-12-07): a message with no Message-ID, or one
that notmuch normalises (a space in it), was archived locally, never moved on
the server, and moved back by the next sync. Message-IDs with raw 8-bit bytes
had the same fate (the IMAP search refuses non-ASCII); the live mailbox held
1,736 of those. Such messages are now found by their IMAP UID, which mbsync's
state records for every file.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sync
from tests.integration.conftest import imap, threads

pytestmark = pytest.mark.integration

HEADERS = {
    "no-id": b"",
    "space-in-id": b"Message-ID: <has space@test.invalid>\r\n",
    "8bit-id": b"Message-ID: <caf\xe9-8bit@test.invalid>\r\n",
}


def _count(conn, folder: str, subject: str) -> int:  # type: ignore[no-untyped-def]
    conn.select(f'"{folder}"', readonly=True)
    typ, data = conn.uid("SEARCH", "SUBJECT", f'"{subject}"')
    return len(data[0].split()) if typ == "OK" and data and data[0] else 0


@pytest.mark.parametrize("kind", list(HEADERS))
def test_archive_and_delete_reach_the_server(
    app_client: TestClient, account: dict, user: str, kind: str
) -> None:
    subject = f"oddid-{kind}"
    raw = (
        b"From: x@test.invalid\r\nTo: "
        + user.encode()
        + b"\r\nSubject: "
        + subject.encode()
        + b"\r\n"
        + HEADERS[kind]
        + b"Date: Mon, 7 Dec 2026 10:00:00 +0000\r\n\r\nbody\r\n"
    )
    conn = imap(user)
    assert conn.append("INBOX", None, None, raw)[0] == "OK"
    conn.logout()
    aid = account["id"]
    sync(app_client, aid)
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    [mid] = ctx.service(aid).nm.search_messages(f"subject:{subject}")

    r = app_client.post(
        f"/api/accounts/{aid}/actions",
        json={"action": "archive", "message_ids": [mid], "source": "inbox"},
    )
    assert r.status_code == 200, r.text
    sync(app_client, aid)
    conn = imap(user)
    assert (_count(conn, "INBOX", subject), _count(conn, "Archive", subject)) == (0, 1)
    conn.logout()
    assert threads(app_client, aid, f"subject:{subject} and tag:inbox")["threads"] == []
    assert len(threads(app_client, aid, f"subject:{subject} and tag:archive")["threads"]) == 1

    # Trash it from Archive, then delete it for good: found by UID each time.
    # (Without a Message-ID, notmuch names a message by a hash of its file,
    # so the downloaded copy may have a new id: the UI acts on what it lists.)
    [mid] = ctx.service(aid).nm.search_messages(f"subject:{subject}", include_excluded=True)
    r = app_client.post(
        f"/api/accounts/{aid}/actions",
        json={"action": "trash", "message_ids": [mid], "source": "archive"},
    )
    assert r.status_code == 200, r.text
    sync(app_client, aid)
    conn = imap(user)
    assert (_count(conn, "Archive", subject), _count(conn, "Trash", subject)) == (0, 1)
    conn.logout()
    [mid] = ctx.service(aid).nm.search_messages(f"subject:{subject}", include_excluded=True)
    r = app_client.post(
        f"/api/accounts/{aid}/actions",
        json={"action": "delete_forever", "message_ids": [mid], "source": "trash"},
    )
    assert r.status_code == 200, r.text
    sync(app_client, aid)
    conn = imap(user)
    assert _count(conn, "Trash", subject) == 0
    conn.logout()
    assert threads(app_client, aid, f"subject:{subject}")["threads"] == []
