"""metomail — self-hosted, local-first webmail."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("metomail")
except PackageNotFoundError:  # running from a source checkout without install
    __version__ = "1.0.0.dev0"
