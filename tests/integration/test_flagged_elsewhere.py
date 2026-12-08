"""Messages another mail client flagged \\Deleted stay on the server.

Some clients delete by flagging and leave the expunge for later, so the user
can still undelete. mbsync ran with ``Expunge Both`` and expunged them on the
next sync, for good (review of the round-5 expunge fix). metomail makes its
own deletions on the server (``WriteClient``), so mbsync expunges only the
local side now.

Known gap: undeleting it in the other client does not bring it back in
metomail (mbsync has settled that pair); it stays safe on the server.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import imap

pytestmark = pytest.mark.integration


def _raw(mid: str, subject: str) -> bytes:
    return (
        f"From: a@x.test\r\nTo: b@x.test\r\nSubject: {subject}\r\n"
        f"Message-ID: <{mid}>\r\nDate: Mon, 1 Jan 2024 10:00:00 +0000\r\n\r\n{subject}\r\n"
    ).encode()


def _on_server(user: str, folder: str, mid: str) -> int:
    conn = imap(user)
    try:
        return len(seed.search(conn, folder, f'HEADER Message-ID "<{mid}>"'))
    finally:
        conn.logout()


def _flag(user: str, folder: str, mid: str, how: str) -> None:
    conn = imap(user)
    try:
        conn.select(f'"{folder}"')
        typ, data = conn.uid("SEARCH", None, "HEADER", "Message-ID", f'"<{mid}>"')
        assert typ == "OK"
        [uid] = data[0].split()
        assert conn.uid("STORE", uid, how, "(\\Deleted)")[0] == "OK"
    finally:
        conn.logout()


def _shown(client: TestClient, aid: str, mid: str) -> int:
    r = client.get(f"/api/accounts/{aid}/threads", params={"q": f"id:{mid}"})
    assert r.status_code == 200, r.text
    return len(r.json()["threads"])


def test_a_new_message_flagged_elsewhere_survives_a_sync(
    app_client: TestClient, account: dict
) -> None:
    user = account["email"]
    conn = imap(user)
    assert conn.append("INBOX", "(\\Deleted)", None, _raw("new@x.test", "New"))[0] == "OK"
    conn.logout()
    assert sync(app_client, account["id"])["state"] == "idle"
    assert _on_server(user, "INBOX", "new@x.test") == 1, "mbsync expunged it"


def test_a_synced_message_flagged_elsewhere_survives_and_can_be_undeleted(
    app_client: TestClient, account: dict
) -> None:
    user, aid = account["email"], account["id"]
    mid = "seed23@test.invalid"  # the first in Archive (seed.FOLDERS order)
    assert _on_server(user, "Archive", mid) == 1
    assert _shown(app_client, aid, mid) == 1
    _flag(user, "Archive", mid, "+FLAGS.SILENT")
    assert sync(app_client, account["id"])["state"] == "idle"
    assert _on_server(user, "Archive", mid) == 1, "mbsync expunged it"
    assert _shown(app_client, aid, mid) == 0  # deleted, as far as the other client said
    # Undeleted in the other client: still there, and not flagged again.
    _flag(user, "Archive", mid, "-FLAGS.SILENT")
    assert sync(app_client, account["id"])["state"] == "idle"
    assert _on_server(user, "Archive", mid) == 1
    conn = imap(user)
    try:
        assert seed.search(conn, "Archive", f'DELETED HEADER Message-ID "<{mid}>"') == [], (
            "the next sync flagged it \\Deleted again"
        )
    finally:
        conn.logout()
