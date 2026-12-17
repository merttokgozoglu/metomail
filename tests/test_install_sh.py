"""install/install.sh with a stub container runtime: no real Docker involved."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "install" / "install.sh"

# The shells /bin/sh is on Debian and Ubuntu, Alpine and macOS.
SHELLS = [["dash"], ["busybox", "sh"], ["bash", "--posix"], ["sh"]]

STUB = """#!/bin/sh
echo "$*" >> "$STUB_LOG"
case "$1" in
    info) exit 0 ;;
    container) exit 1 ;;
    *) exit 0 ;;
esac
"""


def run(shell: list[str], tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "docker"
    stub.write_text(STUB)
    stub.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "STUB_LOG": str(tmp_path / "calls"),
    }
    return subprocess.run(
        [*shell, str(SCRIPT), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        # No controlling terminal, as under cron, CI or `ssh host 'curl | sh'`.
        start_new_session=True,
    )


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: " ".join(s))
def test_a_question_without_a_terminal_is_refused_out_loud(
    shell: list[str], tmp_path: Path
) -> None:
    if not shutil.which(shell[0]):
        pytest.skip(f"{shell[0]} is not installed")
    if not os.path.exists("/dev/tty"):
        pytest.skip("no /dev/tty on this system")
    r = run(shell, tmp_path, "--uninstall", "--purge", "--runtime", "docker")
    # dash, BusyBox and bash --posix used to exit at the question, silently.
    assert "no terminal to ask on" in r.stderr, (r.returncode, r.stdout, r.stderr)
    assert "Kept the volume metomail-data" in r.stdout
    assert r.returncode == 0
    assert "volume rm" not in (tmp_path / "calls").read_text()


CURL_STUB = """#!/bin/sh
# Health checks answer; every port is free.
for a in "$@"; do last=$a; done
case "$last" in */api/health) echo '{"ok":true}'; exit 0 ;; *) exit 7 ;; esac
"""

INSTALL_STUB = """#!/bin/sh
echo "$*" >> "$STUB_LOG"
case "$1" in
    container|inspect) exit 1 ;;
    exec) echo SETUPCODE0123456789abcd; exit 0 ;;
    *) exit 0 ;;
esac
"""


@pytest.mark.parametrize("piped", [False, True])
def test_the_remove_hint_is_a_command_that_runs(piped: bool, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("docker", INSTALL_STUB), ("curl", CURL_STUB)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "STUB_LOG": str(tmp_path / "calls"),
    }
    args = ["--runtime", "docker", "--no-browser"]
    if piped:  # curl -fsSL .../install.sh | sh -s -- ...
        r = subprocess.run(
            ["sh", "-s", "--", *args],
            input=SCRIPT.read_text(),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    else:
        r = subprocess.run(
            ["sh", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60
        )
    assert r.returncode == 0, r.stderr
    assert "Setup code:  SETUPCODE0123456789abcd" in r.stdout
    remove = next(line for line in r.stdout.splitlines() if "Remove:" in line)
    if piped:
        # There is no install.sh on disk to run again.
        assert "curl -fsSL https://github.com/" in remove and "| sh -s -- --uninstall" in remove
    else:
        assert f"sh {SCRIPT} --uninstall" in remove


# An installed container `work` on the volume `work-data`, from an older image.
EXISTING_STUB = """#!/bin/sh
echo "$*" >> "$STUB_LOG"
case "$*" in
    *Mounts*) echo work-data ;;
    *io.metomail.port*) echo 9700 ;;
    *io.metomail.listen*) echo 127.0.0.1 ;;
    *State.Running*) echo true ;;
    "inspect -f {{.Image}} work") echo sha256:old ;;
    "image inspect -f {{.Id}}"*) echo sha256:new ;;
    exec*) exit 3 ;;
esac
exit 0
"""


@pytest.mark.parametrize("action", ["update", "purge"])
def test_without_volume_the_installer_keeps_the_containers_own(action: str, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("docker", EXISTING_STUB), ("curl", CURL_STUB)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "STUB_LOG": str(tmp_path / "calls"),
    }
    args = ["--runtime", "docker", "--name", "work", "--no-browser"]
    if action == "purge":
        args += ["--uninstall", "--purge", "--yes"]
    r = subprocess.run(
        ["sh", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60
    )
    assert r.returncode == 0, r.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    if action == "update":
        # Was `-v metomail-data:/data`: an empty volume, and the setup page again.
        run = next(c for c in calls if c.startswith("run "))
        assert "-v work-data:/data" in run
    else:
        # Was `volume rm metomail-data`: another installation's mail.
        assert "volume rm work-data" in calls
        assert not any("metomail-data" in c for c in calls)
