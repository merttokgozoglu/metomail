"""Reading, sending and translating through the HTTP API, against Dovecot."""

from __future__ import annotations

import json
from email import message_from_bytes, policy

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import PASSWORD, imap, threads

pytestmark = pytest.mark.integration


@pytest.fixture
def rich(app_client: TestClient, account: dict) -> dict:
    conn = imap(account["email"])
    conn.append("INBOX", None, None, seed.rich_message(account["email"]))
    conn.logout()
    sync(app_client, account["id"])
    return account


def _rich_thread(client: TestClient, aid: str) -> dict:
    tid = threads(client, aid, 'subject:"Quarterly planning"')["threads"][0]["thread_id"]
    return client.get(f"/api/accounts/{aid}/threads/{tid}").json()


def test_message_view_inlines_pictures_and_reads_invitations(
    app_client: TestClient, rich: dict
) -> None:
    msg = _rich_thread(app_client, rich["id"])["messages"][0]
    assert "data:image/png;base64," in msg["body_html"]
    assert msg["calendar_events"][0]["summary"] == "Planning"
    assert msg["has_attachment"] is True


def test_attachments_download_with_a_constant_type(app_client: TestClient, rich: dict) -> None:
    aid = rich["id"]
    mid = "rich-1@test.invalid"
    items = app_client.get(f"/api/accounts/{aid}/message/attachments", params={"id": mid}).json()
    pdf = next(a for a in items if a["filename"] == "agenda.pdf")
    r = app_client.get(
        f"/api/accounts/{aid}/message/part", params={"id": mid, "index": pdf["index"]}
    )
    assert r.status_code == 200
    assert r.content == b"%PDF-1.4 fake"
    assert r.headers["content-type"] == "application/octet-stream"
    assert "agenda.pdf" in r.headers["content-disposition"]
    missing = app_client.get(f"/api/accounts/{aid}/message/part", params={"id": mid, "index": 999})
    assert missing.status_code == 404


def test_inline_route_serves_only_pictures(app_client: TestClient, rich: dict) -> None:
    aid = rich["id"]
    r = app_client.get(
        f"/api/accounts/{aid}/inline",
        params={"id": "rich-1@test.invalid", "cid": "chart@test.invalid"},
    )
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert "sandbox" in r.headers["content-security-policy"]


def test_raw_message_download(app_client: TestClient, rich: dict) -> None:
    r = app_client.get(
        f"/api/accounts/{rich['id']}/message/raw", params={"id": "rich-1@test.invalid"}
    )
    assert r.status_code == 200
    assert b"Subject: Quarterly planning" in r.content


def test_snippets_and_message_mode(app_client: TestClient, rich: dict) -> None:
    aid = rich["id"]
    page = threads(app_client, aid, "in:inbox")
    ids = ",".join(t["thread_id"] for t in page["threads"])
    snips = app_client.get(f"/api/accounts/{aid}/snippets", params={"ids": ids}).json()
    assert any("Agenda attached" in s for s in snips.values())
    msgs = app_client.get(
        f"/api/accounts/{aid}/threads", params={"q": "in:inbox", "conversation": "false"}
    ).json()
    assert msgs["total"] == page["total"]
    first = msgs["threads"][0]
    one = app_client.get(f"/api/accounts/{aid}/message", params={"id": first["message_id"]})
    assert one.status_code == 200


def test_unread_spam_and_delete_forever(app_client: TestClient, account: dict) -> None:
    aid, email = account["id"], account["email"]
    tid = threads(app_client, aid, "in:inbox")["threads"][0]["thread_id"]
    app_client.post(f"/api/accounts/{aid}/actions", json={"action": "unread", "thread_ids": [tid]})
    assert threads(app_client, aid, f"thread:{tid} is:unread")["total"] == 1
    app_client.post(f"/api/accounts/{aid}/actions", json={"action": "spam", "thread_ids": [tid]})
    sync(app_client, aid)
    conn = imap(email)
    assert seed.folder_count(conn, "Junk") == seed.FOLDERS["Junk"] + 1
    conn.logout()
    trashed = threads(app_client, aid, "in:trash")["threads"][0]["thread_id"]
    r = app_client.post(
        f"/api/accounts/{aid}/actions", json={"action": "delete_forever", "thread_ids": [trashed]}
    )
    assert r.status_code == 200
    sync(app_client, aid)
    conn = imap(email)
    assert seed.folder_count(conn, "Trash") == seed.FOLDERS["Trash"] - 1
    conn.logout()


def test_unknown_action_and_bad_ids(app_client: TestClient, account: dict) -> None:
    aid = account["id"]
    assert (
        app_client.post(
            f"/api/accounts/{aid}/actions", json={"action": "explode", "thread_ids": []}
        ).status_code
        == 400
    )
    assert (
        app_client.post(
            f"/api/accounts/{aid}/actions", json={"action": "read", "thread_ids": ["not-hex"]}
        ).status_code
        == 400
    )
    assert app_client.get(f"/api/accounts/{aid}/threads/zzz").status_code == 400
    assert app_client.get("/api/accounts/nope/threads").status_code == 404


def test_label_settings_and_delete(app_client: TestClient, account: dict) -> None:
    aid = account["id"]
    tid = threads(app_client, aid, "in:inbox")["threads"][0]["thread_id"]
    app_client.post(
        f"/api/accounts/{aid}/labels/apply", json={"thread_ids": [tid], "add": ["temp"]}
    )
    r = app_client.post(
        f"/api/accounts/{aid}/labels/settings",
        json={"name": "temp", "key": "list_visibility", "value": "hide"},
    )
    assert r.status_code == 200
    label = app_client.get(f"/api/accounts/{aid}/sidebar").json()["labels"][0]
    assert label["visibility"] == "hide"
    bad = app_client.post(
        f"/api/accounts/{aid}/labels/settings",
        json={"name": "temp", "key": "list_visibility", "value": "maybe"},
    )
    assert bad.status_code == 400
    assert (
        app_client.post(
            f"/api/accounts/{aid}/labels/apply", json={"thread_ids": [tid], "add": ["inbox"]}
        ).status_code
        == 400
    )
    app_client.post(f"/api/accounts/{aid}/labels/delete", json={"name": "temp"})
    assert app_client.get(f"/api/accounts/{aid}/sidebar").json()["labels"] == []


def test_send_through_smtp(
    monkeypatch: pytest.MonkeyPatch, app_client: TestClient, account: dict
) -> None:
    from metomail import smtp as smtp_mod

    aid = account["id"]
    delivered: list = []

    class FakeSMTP:
        def __init__(self, *a, **kw):
            pass

        def login(self, *a):
            pass

        def sendmail(self, from_addr, to_addrs, msg):
            delivered.append((message_from_bytes(msg, policy=policy.default), to_addrs))

        def quit(self):
            pass

    monkeypatch.setattr(smtp_mod.smtplib, "SMTP_SSL", FakeSMTP)
    # Adding SMTP checks the login first: against the fake server here.
    r = app_client.patch(
        f"/api/accounts/{aid}",
        json={
            "smtp": {
                "host": "smtp.test.invalid",
                "port": 465,
                "security": "ssl",
                "username": account["email"],
            },
            "name": "Tester",
        },
    )
    assert r.status_code == 200, r.text
    original = threads(app_client, aid, "in:inbox")["threads"][0]
    detail = app_client.get(f"/api/accounts/{aid}/threads/{original['thread_id']}").json()
    reply_to = detail["messages"][0]["id"]
    data = {
        "to": ["friend@example.org"],
        "subject": "Re: hi",
        "body": "Thanks!",
        "in_reply_to": f"<{reply_to}>",
        "references": f"<{reply_to}>",
    }
    r = app_client.post(
        f"/api/accounts/{aid}/send",
        data={"data": json.dumps(data)},
        files={"attachments": ("note.txt", b"hello", "text/plain")},
    )
    assert r.status_code == 200, r.text
    msg, to = delivered[0]
    assert to == ["friend@example.org"]
    assert msg["From"] == f"Tester <{account['email']}>"
    # The upload went out: until 1.1.x every attachment was dropped, and
    # this test uploaded one without looking for it.
    [att] = list(msg.iter_attachments())
    assert att.get_filename() == "note.txt" and att.get_content() == "hello"
    sync(app_client, aid)
    conn = imap(account["email"])
    assert seed.folder_count(conn, "Sent") == seed.FOLDERS["Sent"] + 1
    [uid] = seed.search(conn, "Sent", f'HEADER Message-ID "{r.json()["message_id"]}"')
    typ, data = conn.fetch(uid, "(BODY.PEEK[])")
    assert typ == "OK" and b'filename="note.txt"' in data[0][1], "no attachment in the Sent copy"
    conn.logout()
    assert threads(app_client, aid, f'id:"{reply_to}" is:replied')["total"] == 1


def test_send_rejects_bad_input(app_client: TestClient, account: dict) -> None:
    aid = account["id"]
    r = app_client.post(
        f"/api/accounts/{aid}/send",
        data={"data": json.dumps({"to": ["x"], "subject": "s", "body": ""})},
    )
    assert r.status_code in (400, 502)
    assert app_client.post(f"/api/accounts/{aid}/send", data={"data": "{"}).status_code == 400


def test_translation(monkeypatch: pytest.MonkeyPatch, app_client: TestClient) -> None:
    from metomail import translate as tr

    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    assert (
        app_client.post("/api/translate", json={"text": "hallo", "target": "en"}).status_code == 404
    )
    ctx.translator = tr.Translator("https://lt.test.invalid")
    seen: dict = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def read(self, n):
            return json.dumps(
                {"translatedText": "hello", "detectedLanguage": {"language": "nl"}}
            ).encode()

    def fake_urlopen(req, timeout):
        seen["body"] = json.loads(req.data)
        return Resp()

    monkeypatch.setattr(tr.urllib.request, "urlopen", fake_urlopen)
    r = app_client.post("/api/translate", json={"html": "<b>hallo</b>", "target": "en"})
    assert r.json() == {"translated": "hello", "detected_language": "nl", "target": "en"}
    assert seen["body"]["format"] == "html"
    cfg = app_client.get("/api/config").json()
    assert cfg["translation"] == {"enabled": True, "host": "lt.test.invalid"}


def test_account_update_and_sync_endpoints(app_client: TestClient, account: dict) -> None:
    aid = account["id"]
    r = app_client.patch(f"/api/accounts/{aid}", json={"signature": "-- me", "save_sent": False})
    assert r.json()["signature"] == "-- me" and r.json()["save_sent"] is False
    # Dovecot accepts any user name, but only with its one password: a new
    # password is checked against the server before it is stored.
    r = app_client.patch(f"/api/accounts/{aid}", json={"password": "wrong"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["kind"] == "auth"
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    assert ctx.accounts.password(aid) == PASSWORD
    assert app_client.post(f"/api/accounts/{aid}/sync").status_code == 200
    status = app_client.get("/api/sync/status").json()
    assert aid in status
    listed = app_client.get("/api/accounts").json()["accounts"]
    assert [a["auth"] for a in listed] == ["password"]
    # No credential, and no field that looks like one ("auth" names the method).
    shown = json.dumps([{k: v for k, v in a.items() if k != "auth"} for a in listed])
    assert "password" not in shown.lower().replace("app password", "")
    for secret in (PASSWORD, "wrong"):
        assert secret not in json.dumps(listed)


def test_guards_on_selections_and_system_labels(app_client: TestClient, account: dict) -> None:
    aid = account["id"]
    r = app_client.post(
        f"/api/accounts/{aid}/actions", json={"action": "trash", "query": "larger:10M"}
    )
    assert r.status_code == 400
    r = app_client.post(
        f"/api/accounts/{aid}/labels/rename", json={"name": "unread", "new_name": "whatever"}
    )
    assert r.status_code == 400
    before = app_client.get(f"/api/accounts/{aid}").json()
    r = app_client.patch(f"/api/accounts/{aid}", json={"name": "two\nlines"})
    assert r.status_code == 400
    assert app_client.get(f"/api/accounts/{aid}").json()["name"] == before["name"]
