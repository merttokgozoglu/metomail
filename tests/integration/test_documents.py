"""Search inside attached documents, with mail that comes from the server and
goes again."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests import documents as made
from tests.conftest import sync
from tests.integration.conftest import imap, threads
from tests.integration.test_agents_mail import ok, tool  # noqa: F401
from tests.test_extract import pytestmark as reads_documents

pytestmark = [pytest.mark.integration, reads_documents]


def _read_all(client: TestClient) -> None:
    reader = client.app.state.ctx.documents  # type: ignore[attr-defined]
    with reader._change:
        assert reader._change.wait_for(lambda: not reader._waiting and not reader._now, 60)
    assert not reader.unreadable


def _found(client: TestClient, aid: str, query: str) -> list[tuple[str, list[str]]]:
    found = threads(client, aid, query)["threads"]
    return [(t["subject"], t["found_in"]["names"] if t["found_in"] else []) for t in found]


@pytest.fixture
def bills(app_client: TestClient, account: dict) -> dict:
    conn = imap(account["email"])
    for month, text in (("January", "Elektrik FATURASI 4711"), ("February", "Su faturası 0815")):
        mail = made.message(
            f"{month}@test.invalid", {f"{month}.pdf": made.pdf(text)}, subject=f"{month}'s bill"
        )
        conn.append("INBOX", None, None, mail.as_bytes().replace(b"\n", b"\r\n"))
    sync(app_client, account["id"])
    _read_all(app_client)
    conn.logout()
    return account


def test_what_a_sync_brings_is_found(app_client: TestClient, bills: dict) -> None:
    aid = bills["id"]
    assert _found(app_client, aid, "elektrik") == [("January's bill", ["January.pdf"])]
    assert len(_found(app_client, aid, "fatura*")) == 2
    assert _found(app_client, aid, "fatura* -elektrik") == [("February's bill", ["February.pdf"])]
    assert _found(app_client, aid, 'subject:"February\'s bill"') == [("February's bill", [])]
    state = app_client.get(f"/api/accounts/{aid}/documents").json()
    assert state["searched"] and (state["text"], state["unsearched"]) == (2, None)


def test_it_stays_found_when_it_moves_and_goes_when_it_is_deleted(
    app_client: TestClient, bills: dict
) -> None:
    aid = bills["id"]
    r = app_client.post(
        f"/api/accounts/{aid}/actions", json={"action": "archive", "query": "elektrik"}
    )
    assert r.status_code == 200 and r.json()["messages"] == 1, r.text
    sync(app_client, aid)  # moves it on the server, and then here
    _read_all(app_client)
    assert _found(app_client, aid, "elektrik -in:inbox") == [("January's bill", ["January.pdf"])]
    conn = imap(bills["email"])
    conn.select("Archive")
    _, found = conn.search(None, 'HEADER Message-ID "January@test.invalid"')
    assert len(found[0].split()) == 1
    conn.store(found[0], "+FLAGS", "(\\Deleted)")  # on another device
    conn.expunge()
    conn.logout()
    sync(app_client, aid)
    _read_all(app_client)
    index = app_client.app.state.ctx.service(aid).documents  # type: ignore[attr-defined]
    assert index.find("elektrik") == []
    assert index.counts()["text"] == 1


def test_an_agent_learns_the_name_and_not_the_text(
    bills: dict,
    tool,  # noqa: F811
) -> None:
    found = ok(tool("search_mail", query="elektrik"))
    assert [c["matching_documents"] for c in found["conversations"]] == [["January.pdf"]]
    assert "4711" not in str(found)
    assert "documents_not_searched_yet" not in found


def test_an_agent_learns_what_was_not_searched(
    app_client: TestClient,
    bills: dict,
    tool,  # noqa: F811
) -> None:
    index = app_client.app.state.ctx.service(bills["id"]).documents  # type: ignore[attr-defined]
    for left, stopped, said in (
        (7, "", {"messages_left": 7, "of": 9}),
        (7, "no room", {"messages_left": 7, "of": 9, "stopped": "no room"}),
        (0, "no room", {"stopped": "no room"}),
    ):
        index.left, index.total, index.stopped = left, 9, stopped
        assert ok(tool("search_mail", query="elektrik"))["documents_not_searched_yet"] == said


def test_an_account_takes_its_index_with_it(app_client: TestClient, bills: dict) -> None:
    aid = bills["id"]
    index = app_client.app.state.ctx.service(aid).documents.path  # type: ignore[attr-defined]
    assert index.exists()
    assert app_client.delete(f"/api/accounts/{aid}").status_code == 200
    assert not list(index.parent.glob("attachments*"))
