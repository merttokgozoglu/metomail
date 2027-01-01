"""What the connection test says when a server setting is wrong.

It used to pass on the library's words: "TLS handshake failed:
WRONG_VERSION_NUMBER", "The server refused the connection: TLS not supported
by server", "[Errno -2] Name or service not known", or a 20-second
"Timed out" for a plain connection to an SSL/TLS port.
"""

from __future__ import annotations

import imaplib
import smtplib
import socket
import ssl
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from metomail import smtp
from metomail.accounts import Server
from metomail.imap import ImapError, connect
from metomail.providers import explain


@pytest.fixture
def plain_imap() -> Iterator[int]:
    """A plain-text IMAP server without STARTTLS: greets, answers CAPABILITY."""
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]

    def handle(conn: socket.socket) -> None:
        with conn:
            conn.sendall(b"* OK fake IMAP ready\r\n")
            data = b""
            while True:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    return
                if not chunk:
                    return
                data += chunk
                while b"\r\n" in data:
                    line, data = data.split(b"\r\n", 1)
                    tag, _, command = line.partition(b" ")
                    if command.upper().startswith(b"CAPABILITY"):
                        conn.sendall(
                            b"* CAPABILITY IMAP4rev1 AUTH=PLAIN\r\n" + tag + b" OK done\r\n"
                        )
                    else:
                        conn.sendall(tag + b" BAD no\r\n")

    def serve() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    yield port
    listener.close()


def _test(client: TestClient, imap: dict[str, Any], **extra: Any) -> dict[str, Any]:
    r = client.post(
        "/api/accounts/test",
        json={"email": "d-test@example.test", "imap": imap, "password": "pw", **extra},
    )
    assert r.status_code == 422, r.text
    detail: dict[str, Any] = r.json()["detail"]
    return detail


def test_ssl_on_a_plain_port_says_which_setting_to_change(
    app_client: TestClient, plain_imap: int
) -> None:
    imap = {"host": "127.0.0.1", "port": plain_imap, "security": "ssl", "username": "u"}
    detail = _test(app_client, imap)
    assert detail["kind"] == "tls"
    assert detail["message"] == (
        f"The incoming (IMAP) server 127.0.0.1:{plain_imap} does not speak SSL/TLS on port "
        f"{plain_imap}. Choose STARTTLS (usually port 143), or SSL/TLS with port 993."
    )


def test_starttls_on_a_server_without_it(app_client: TestClient, plain_imap: int) -> None:
    imap = {"host": "127.0.0.1", "port": plain_imap, "security": "starttls", "username": "u"}
    detail = _test(app_client, imap)
    # Was kind "protocol": "The server refused the connection: TLS not supported by server".
    assert detail["kind"] == "tls"
    assert "does not offer STARTTLS" in detail["message"]
    assert "Choose SSL/TLS (usually port 993)" in detail["message"]


def test_an_smtp_name_that_does_not_resolve_is_named(
    app_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("metomail.api.accounts.probe", lambda server, credential: _Found())
    imap = {"host": "imap.example.test", "port": 993, "security": "ssl", "username": "u"}
    smtp_server = {"host": "smtp.nosuch.invalid", "port": 465, "security": "ssl", "username": "u"}
    detail = _test(app_client, imap, smtp=smtp_server)
    # Was "Cannot reach the SMTP server: [Errno -2] Name or service not known".
    assert detail["kind"] == "network"
    assert detail["message"] == (
        "The outgoing (SMTP) server smtp.nosuch.invalid was not found: check the server name."
    )


class _Found:
    def to_dict(self) -> dict[str, Any]:
        return {"provider": "generic"}


# --- the explanations on their own ----------------------------------------------


def _imap_error(cause: BaseException, message: str = "x", kind: str = "network") -> ImapError:
    try:
        raise cause
    except BaseException as inner:
        try:
            raise ImapError(message, kind) from inner
        except ImapError as outer:
            return outer


def _smtp_error(cause: BaseException) -> smtp.SendError:
    try:
        raise cause
    except BaseException as inner:
        try:
            raise smtp.SendError(f"Cannot reach the SMTP server: {inner}", "network") from inner
        except smtp.SendError as outer:
            return outer


def test_a_plain_connection_to_an_ssl_port_is_not_a_network_problem() -> None:
    # 20 seconds of waiting, then "Timed out connecting" (kind network).
    server = Server("mail.example.test", 993, "starttls", "u")
    message, kind = explain(server, "imap", _imap_error(TimeoutError("timed out"))) or ("", "")
    assert kind == "tls"
    assert "Port 993 expects SSL/TLS from the start" in message
    smtp_server = Server("mail.example.test", 465, "starttls", "u")
    closed = smtplib.SMTPServerDisconnected("Connection unexpectedly closed: timed out")
    message, kind = explain(smtp_server, "smtp", _smtp_error(closed)) or ("", "")
    assert kind == "tls" and "Port 465 expects SSL/TLS" in message


def test_a_real_timeout_stays_a_network_problem() -> None:
    server = Server("10.255.255.1", 993, "ssl", "u")
    message, kind = explain(server, "imap", _imap_error(TimeoutError())) or ("", "")
    assert kind == "network"
    assert message.startswith("The incoming (IMAP) server 10.255.255.1:993 did not answer in time")


def test_an_untrusted_certificate_names_the_server() -> None:
    error = ssl.SSLCertVerificationError(1, "certificate verify failed")
    error.verify_message = "self-signed certificate"
    server = Server("mail.example.test", 465, "ssl", "u")
    message, kind = explain(server, "smtp", _smtp_error(error)) or ("", "")
    # Was "SMTP TLS error: CERTIFICATE_VERIFY_FAILED".
    assert kind == "tls"
    assert "mail.example.test:465" in message and "(self-signed certificate)" in message


def test_a_refused_port_and_an_auth_failure() -> None:
    server = Server("mail.example.test", 994, "ssl", "u")
    message, _ = explain(server, "imap", _imap_error(ConnectionRefusedError(111, "x"))) or ("", "")
    assert "refused the connection: nothing answers on port 994" in message
    # Wrong passwords keep the server's own words.
    assert explain(server, "imap", ImapError("Login failed. ...", "auth")) is None


@pytest.mark.parametrize(
    ("said", "kind"),
    [
        ("[LIMIT] Maximum number of connections from user+IP exceeded", "limit"),
        ("[ALERT] Too many simultaneous connections. (Failure)", "limit"),
        ("[UNAVAILABLE] Temporary authentication failure", "limit"),
        ("[AUTHENTICATIONFAILED] Invalid credentials (Failure)", "auth"),
        ("LOGIN failed", "auth"),
    ],
)
def test_too_many_connections_are_no_wrong_password(
    monkeypatch: pytest.MonkeyPatch, said: str, kind: str
) -> None:
    class Refusing:
        capabilities = ("IMAP4REV1",)

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def login(self, user: str, password: str) -> None:
            raise imaplib.IMAP4.error(said.encode())

        def logout(self) -> None:
            pass

    monkeypatch.setattr(
        "metomail.imap.imaplib.IMAP4",
        type("IMAP4", (Refusing,), {"error": imaplib.IMAP4.error, "abort": imaplib.IMAP4.abort}),
    )
    with pytest.raises(ImapError) as caught:
        connect(Server("mail.example.test", 143, "none", "me"), "secret")
    assert caught.value.kind == kind
    assert said in str(caught.value)
