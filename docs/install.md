# Installing metomail

One command on Linux, macOS and Windows. It installs metomail as a
container, opens your browser on the setup page with the one-time code filled
in, and updates metomail when you run it again.

**Linux and macOS** (Terminal):

```bash
curl -fsSL https://github.com/merttokgozoglu/metomail/releases/latest/download/install.sh | sh
```

**Windows** (PowerShell):

```powershell
irm https://github.com/merttokgozoglu/metomail/releases/latest/download/install.ps1 | iex
```

Then choose your password in the browser and add your mail account. That is
all.

These addresses are the GitHub releases. Releases made on GitLab carry the
same files: replace the start of the address with the project's
`https://<gitlab host>/<group>/metomail/-/releases/permalink/latest/downloads/`
and pass `--image` with that project's registry path (see below).

## What the installer does

1. **Finds a container runtime.** Docker (Docker Desktop, OrbStack, Colima,
   Docker Engine) or Podman. If one is installed but not running, it starts it.
   If there is none, it offers to install **Podman** — with Homebrew on macOS,
   winget on Windows, or your distribution's package manager on Linux — and
   asks before doing so (`--yes` / `-Yes` skips the question). Docker Desktop
   and Podman on Windows both need WSL 2; the installer tells you if it is
   missing.
2. **Runs metomail**: pulls `ghcr.io/merttokgozoglu/metomail` (or the
   image given with `--image`), starts it with
   your data in a volume (`metomail-data`), a restart policy, and the port
   bound to `127.0.0.1` only — port 9700, or the next free one.
3. **Keeps it running**: the container restarts with the runtime. With Podman
   on macOS or Windows, a login item (LaunchAgent / scheduled task) starts the
   Podman machine and metomail when you sign in; on Linux, Podman's restart
   service is enabled.
4. **Waits until metomail answers**, reads the one-time setup code with
   `metomail setup-code`, and opens `http://localhost:9700/#setup=<code>`. The
   code is in the part of the address after `#`, which browsers never send to
   a server, and the page removes it as soon as it has read it.

On a server reached over SSH it opens no browser; it prints the address, the
setup code and the tunnel to use from your own computer:

```bash
ssh -L 9700:127.0.0.1:9700 you@server     # then open http://localhost:9700
```

## Options

Same options on both; add them after `sh -s --` on Linux and macOS, or use the
script-block form on Windows. Every option is also an environment variable
(`METOMAIL_PORT`, `METOMAIL_YES=1`, …), which also works with `irm | iex`.

```bash
curl -fsSL .../install.sh | sh -s -- --port 9800 --yes
```

```powershell
& ([scriptblock]::Create((irm .../install.ps1))) -Port 9800 -Yes
```

| install.sh | install.ps1 | Meaning |
|---|---|---|
| `--version TAG` | `-Version TAG` | image version (default `latest`) |
| `--image REF` | `-Image REF` | full image reference, e.g. a local build |
| `--port N` | `-Port N` | port on this machine (default 9700, or the next free one) |
| `--listen ADDR` | `-Listen ADDR` | listen address (default `127.0.0.1`). Anything else serves plain HTTP to your network: put a [TLS proxy](deployment.md#behind-a-reverse-proxy-tls) in front. |
| `--name NAME` | `-Name NAME` | container name (default `metomail`) |
| `--volume NAME` | `-Volume NAME` | data volume (default: the one the container already uses, else `metomail-data`) |
| `--runtime R` | `-Runtime R` | `docker` or `podman` |
| `--yes` | `-Yes` | never ask; install Podman when no runtime exists |
| `--no-browser` | `-NoBrowser` | print the address instead of opening it |
| `--uninstall` | `-Uninstall` | remove the container; your data stays |
| `--purge` | `-Purge` | with uninstall: delete the data volume too (asks first) |

## Updating and removing

Run the installer again: it pulls the newest image and replaces the container,
keeping your data volume, port and listen address. If nothing changed it says
so and leaves metomail running.

`--uninstall` removes the container and the login item; the volume with your
mail and settings stays until you add `--purge`, which asks before deleting it
(and refuses without a terminal unless `--yes` is given). When you ran the
installer through a pipe, pass the options the same way:
`curl -fsSL …/install.sh | sh -s -- --uninstall`.

## Checking the script first

The installers are short and meant to be read. Each release carries them with
a `SHA256SUMS` file:

```bash
curl -fsSLO https://github.com/merttokgozoglu/metomail/releases/latest/download/install.sh
curl -fsSLO https://github.com/merttokgozoglu/metomail/releases/latest/download/SHA256SUMS
sha256sum --ignore-missing -c SHA256SUMS && less install.sh && sh install.sh
```

The whole script is one function called on its last line, so a download that
is cut short runs nothing.

## Without the installer

Docker Compose works as before: see [deployment.md](deployment.md). The
installer is a convenience on top of the same image and volume.

## How it was tested

- macOS with Docker Desktop: install, run again (no change), update to
  another image, the setup code surviving two container replacements,
  setup with that code, uninstall, purge (refused without a terminal, also
  under dash and BusyBox), a busy
  port 9700.
- Alpine Linux with BusyBox `sh` and only `wget` (Docker in Docker).
- Debian 13 without any container runtime: the installer installed Podman
  with apt and ran metomail under it.
- `install.ps1` under PowerShell 7.5 against Docker: install, idempotent re-run,
  options as parameters and as environment variables through `iex`, a busy
  port, purge refusal, uninstall; PSScriptAnalyzer clean.
- CI runs both installers against every image it builds, and parses the
  PowerShell script under Windows PowerShell 5.1.

Not tested on real Windows yet: the winget, WSL and Docker Desktop start-up
paths and the logon task. Reports welcome.
