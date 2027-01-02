"""Runtime settings, read once from the environment.

Everything a deployment can tune is an environment variable, so a container,
a systemd unit and a developer shell are configured the same way. State that
changes at runtime (accounts, the password, preferences) lives in the data
directory instead; see ``metomail.store``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _default_data_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "metomail"


def default_gateway(route_file: str = "/proc/net/route") -> str | None:
    """The default gateway of this (Linux) network namespace.

    Inside a container that is the Docker host, which is where a reverse proxy
    running on the host connects from.
    """
    try:
        with open(route_file) as f:
            for line in f.readlines()[1:]:
                fields = line.split()
                if len(fields) > 2 and fields[1] == "00000000":
                    raw = fields[2]
                    return ".".join(str(int(raw[i : i + 2], 16)) for i in (6, 4, 2, 0))
    except (OSError, ValueError):
        return None
    return None


def resolve_proxies(entries: tuple[str, ...]) -> list[str]:
    """Expand the ``gateway`` keyword in METOMAIL_TRUSTED_PROXIES."""
    out: list[str] = []
    for entry in entries:
        if entry == "gateway":
            gw = default_gateway()
            if gw:
                out.append(gw)
        else:
            out.append(entry)
    return out


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _count(name: str, default: int) -> int:
    """A count that cannot be negative: -1 does not mean "unlimited" here."""
    value = _int(name, default)
    if value < 0:
        raise ValueError(f"{name} cannot be negative, got {value}")
    return value


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=_default_data_dir)
    host: str = "127.0.0.1"
    port: int = 9700
    # Addresses whose X-Forwarded-* headers are believed. Only these may tell
    # the app who the client is; everyone else is identified by the socket.
    trusted_proxies: tuple[str, ...] = ("127.0.0.1", "::1")
    auth_enabled: bool = True
    sync_interval: int = 300
    # People one agent token may send to in an hour; 0: agents never send.
    agent_recipients_per_hour: int = 50
    # Read attached documents, so that a search finds what is in them.
    attachment_search: bool = True
    log_level: str = "info"
    frontend_dir: Path | None = None
    # Where the web UI looks for exports and backups to import; None means
    # <data>/import. The command line imports from anywhere.
    import_dir: Path | None = None

    def __post_init__(self) -> None:
        # Accept str paths from callers; everything below assumes Path.
        object.__setattr__(self, "data_dir", Path(self.data_dir))
        if self.frontend_dir is not None:
            object.__setattr__(self, "frontend_dir", Path(self.frontend_dir))
        if self.import_dir is not None:
            object.__setattr__(self, "import_dir", Path(self.import_dir))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "metomail.db"

    @property
    def accounts_dir(self) -> Path:
        return self.data_dir / "accounts"

    @property
    def mail_root(self) -> Path:
        return self.data_dir / "mail"

    @property
    def imports(self) -> Path:
        return self.import_dir or self.data_dir / "import"

    @classmethod
    def from_env(cls) -> Settings:
        data_dir = os.environ.get("METOMAIL_DATA_DIR", "").strip()
        proxies = os.environ.get("METOMAIL_TRUSTED_PROXIES", "").strip()
        frontend = os.environ.get("METOMAIL_FRONTEND_DIR", "").strip()
        import_dir = os.environ.get("METOMAIL_IMPORT_DIR", "").strip()
        return cls(
            data_dir=Path(data_dir).expanduser() if data_dir else _default_data_dir(),
            host=os.environ.get("METOMAIL_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=_int("METOMAIL_PORT", 9700),
            trusted_proxies=tuple(p.strip() for p in proxies.split(",") if p.strip())
            or ("127.0.0.1", "::1"),
            auth_enabled=_flag("METOMAIL_AUTH", True),
            sync_interval=max(0, _int("METOMAIL_SYNC_INTERVAL", 300)),
            agent_recipients_per_hour=_count("METOMAIL_AGENT_RECIPIENTS_PER_HOUR", 50),
            attachment_search=_flag("METOMAIL_ATTACHMENT_SEARCH", True),
            log_level=os.environ.get("METOMAIL_LOG_LEVEL", "info").strip().lower() or "info",
            frontend_dir=Path(frontend) if frontend else None,
            import_dir=Path(import_dir).expanduser() if import_dir else None,
        )

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.accounts_dir, self.mail_root):
            path.mkdir(parents=True, exist_ok=True)
        os.chmod(self.data_dir, 0o700)
