"""Login attempts and request sizes, under pressure.

From the robustness audit (2026-12-07): sixty parallel wrong passwords were
all evaluated (the lockout was checked before the slow hash and recorded
after it), and a 64 MB body to the unauthenticated login was read, parsed and
hashed.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from metomail.app import create_app
from metomail.settings import Settings

PASSWORD = "correct horse battery"


def _app(tmp_path: Path):  # type: ignore[no-untyped-def]
    app = create_app(Settings(data_dir=tmp_path / "d"), start_sync=False)
    app.state.ctx.auth.set_password(PASSWORD)
    return app


async def _logins(app, passwords: list[str]) -> list[int]:  # type: ignore[no-untyped-def]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        rs = await asyncio.gather(
            *(c.post("/api/auth/login", json={"password": p}) for p in passwords)
        )
    return [r.status_code for r in rs]


def test_parallel_guesses_cannot_get_past_the_lockout(tmp_path: Path) -> None:
    app = _app(tmp_path)
    codes = asyncio.run(_logins(app, [f"guess-{i}" for i in range(60)]))
    assert codes.count(401) <= app.state.ctx.auth.MAX_FAILURES
    assert codes.count(429) >= 60 - app.state.ctx.auth.MAX_FAILURES


def test_the_right_password_still_works_after_a_few_mistakes(tmp_path: Path) -> None:
    app = _app(tmp_path)
    assert asyncio.run(_logins(app, ["nope", "wrong"])) == [401, 401]
    assert asyncio.run(_logins(app, [PASSWORD])) == [200]
    # Success forgets the earlier failures.
    assert asyncio.run(_logins(app, ["x"] * 9)).count(429) == 0


def test_an_oversized_body_is_refused_before_it_is_read(tmp_path: Path) -> None:
    app = _app(tmp_path)

    async def go(size: int, chunked: bool) -> int:
        transport = httpx.ASGITransport(app=app)
        body = b'{"password": "' + b"a" * size + b'"}'
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            if chunked:

                async def stream():  # type: ignore[no-untyped-def]
                    for i in range(0, len(body), 65536):
                        yield body[i : i + 65536]

                r = await c.post(
                    "/api/auth/login",
                    content=stream(),
                    headers={"content-type": "application/json"},
                )
            else:
                r = await c.post(
                    "/api/auth/login", content=body, headers={"content-type": "application/json"}
                )
            return r.status_code

    assert asyncio.run(go(8 * 1024 * 1024, chunked=False)) == 413
    assert asyncio.run(go(8 * 1024 * 1024, chunked=True)) == 413
    assert asyncio.run(go(100, chunked=False)) == 401
