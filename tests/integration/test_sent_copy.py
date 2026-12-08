"""A Sent copy is filed once, however often its queued change runs.

A crash between the upload and finishing the queued change, or a reply lost
to a timeout after the server had stored the message, ran the change again and
filed a second copy (robustness audit). The server is now asked first.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from metomail.actions import Actions, run_pending
from tests.integration import seed
from tests.integration.conftest import imap

pytestmark = pytest.mark.integration


def _raw(mid: str | None, subject: str) -> bytes:
    head = f"Message-ID:\r\n <{mid}>\r\n" if mid else ""  # folded, as some clients write it
    return (
        f"From: me@x.test\r\nTo: you@x.test\r\nSubject: {subject}\r\n{head}"
        f"Date: Mon, 1 Jan 2024 10:00:00 +0000\r\n\r\n{subject}\r\n"
    ).encode()


def _sent(me: str) -> int:
    conn = imap(me)
    try:
        return seed.folder_count(conn, "Sent")
    finally:
        conn.logout()


def test_a_rerun_sent_copy_is_filed_once(app_client: TestClient, account: dict) -> None:
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    raw = _raw("sent-once@x.test", "Filed once")
    Actions(svc).queue_append("sent", raw)
    assert run_pending(svc) == (1, 0)
    # The same change again, as after a crash before it was marked done.
    Actions(svc).queue_append("sent", raw)
    assert run_pending(svc) == (1, 0)
    assert _sent(me) == seed.FOLDERS["Sent"] + 1
    conn = imap(me)
    assert len(seed.search(conn, "Sent", 'HEADER Message-ID "<sent-once@x.test>"')) == 1
    conn.logout()
    assert not list((svc.accounts.dir(aid) / "outbox").glob("*.eml")), "spool not cleaned up"


def test_other_messages_are_still_filed(app_client: TestClient, account: dict) -> None:
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    for raw in (
        _raw("first@x.test", "One"),
        _raw("second@x.test", "Two"),
        _raw(None, "No id"),
        _raw(None, "No id"),
    ):
        Actions(svc).queue_append("sent", raw)
    assert run_pending(svc) == (4, 0)
    assert _sent(me) == seed.FOLDERS["Sent"] + 4  # without a Message-ID nothing can match
