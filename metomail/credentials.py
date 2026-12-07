"""What an account signs in with: a password, or an OAuth 2.0 access token.

Both are kept out of ``repr`` so a credential that ends up in a log line or a
traceback shows its type and nothing else.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Password:
    value: str = field(repr=False)


@dataclass(frozen=True)
class Bearer:
    """An OAuth 2.0 access token, sent with SASL XOAUTH2."""

    token: str = field(repr=False)


Credential = Password | Bearer


def as_credential(value: str | Credential) -> Credential:
    """Plain strings are passwords (the long-standing call signature)."""
    return Password(value) if isinstance(value, str) else value


def xoauth2(user: str, token: str) -> bytes:
    """The SASL XOAUTH2 initial response (before base64), as Google documents it."""
    if any(c in user + token for c in "\x01\r\n"):
        raise ValueError("Invalid character in XOAUTH2 user or token")
    return f"user={user}\x01auth=Bearer {token}\x01\x01".encode()


def write_private(path: Path, value: str, create_parent: bool = True) -> None:
    """Write a file only its owner can read, atomically."""
    if create_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
