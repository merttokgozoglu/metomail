"""A stand-in for Google's OAuth token endpoint, for unit and end-to-end tests.

It checks what the real one checks that matters here: the PKCE verifier
against the challenge of the authorization URL, and which refresh tokens are
still valid.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def id_token(email: str, verified: bool = True) -> str:
    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    claims = {"iss": "https://accounts.google.com", "email": email, "email_verified": verified}
    return f"{part({'alg': 'RS256'})}.{part(claims)}.c2ln"


class FakeGoogle:
    def __init__(self) -> None:
        self.requests: list[dict[str, str]] = []
        # code -> (email, PKCE challenge)
        self.codes: dict[str, tuple[str, str]] = {}
        self.refresh_tokens: set[str] = set()
        self.issue_refresh = "rt-1"
        self.access_token = "at-1"
        self.expires_in = 3600
        self.scope = (
            "https://mail.google.com/ openid https://www.googleapis.com/auth/userinfo.email"
        )
        self.rotate_to: str | None = None
        self.fail: tuple[int, dict[str, Any]] | None = None
        self.delay = 0.0
        self.email_verified = True
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                form = {
                    k: v[0]
                    for k, v in urllib.parse.parse_qs(self.rfile.read(length).decode()).items()
                }
                fake.requests.append(form)
                if fake.delay:
                    time.sleep(fake.delay)
                status, body = fake.answer(form)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/token"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def approve(self, authorization_url: str, email: str, code: str = "code-1") -> str:
        """What Google does when the person consents: remember the code's challenge."""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(authorization_url).query)
        assert query["code_challenge_method"] == ["S256"]
        self.codes[code] = (email, query["code_challenge"][0])
        return code

    def answer(self, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
        if self.fail:
            return self.fail
        if form.get("grant_type") == "authorization_code":
            entry = self.codes.pop(form.get("code", ""), None)
            if entry is None:
                return 400, {"error": "invalid_grant", "error_description": "Bad code"}
            email, challenge = entry
            verifier = form.get("code_verifier", "")
            digest = hashlib.sha256(verifier.encode()).digest()
            if base64.urlsafe_b64encode(digest).decode().rstrip("=") != challenge:
                return 400, {"error": "invalid_grant", "error_description": "PKCE mismatch"}
            body: dict[str, Any] = {
                "access_token": self.access_token,
                "expires_in": self.expires_in,
                "scope": self.scope,
                "token_type": "Bearer",
                "id_token": id_token(email, self.email_verified),
            }
            if self.issue_refresh:
                self.refresh_tokens.add(self.issue_refresh)
                body["refresh_token"] = self.issue_refresh
            return 200, body
        if form.get("grant_type") == "refresh_token":
            if form.get("refresh_token") not in self.refresh_tokens:
                return 400, {
                    "error": "invalid_grant",
                    "error_description": "Token has been expired or revoked.",
                }
            body = {"access_token": self.access_token, "expires_in": self.expires_in}
            if self.rotate_to:
                self.refresh_tokens.add(self.rotate_to)
                body["refresh_token"] = self.rotate_to
            return 200, body
        return 400, {"error": "unsupported_grant_type"}
