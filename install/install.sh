#!/bin/sh
# metomail installer for Linux and macOS (Windows: install.ps1).
#
#   curl -fsSL https://github.com/merttokgozoglu/metomail/releases/latest/download/install.sh | sh
#   curl -fsSL .../install.sh | sh -s -- --port 9800 --yes
#
# Installs metomail as a container, or updates it when run again:
#   1. finds Docker or Podman, starting it if it is installed but not running;
#      with neither, installs Podman (asks first; --yes to skip the question);
#   2. pulls the image and runs it with a data volume, a restart policy and the
#      port on 127.0.0.1 only;
#   3. waits until it answers, then opens the browser on the setup page with
#      the one-time setup code filled in (or prints it, on a server).
# Your mail and settings live in the volume and survive updates. Every option
# can also be given as an environment variable (METOMAIL_PORT=9800 ...).
#
# The whole script is a function called on the last line, so a download cut
# short runs nothing.

set -eu

usage() {
    cat <<'EOF'
Usage: install.sh [options]

  --version TAG      image version to install (default: latest)
  --image REF        full image reference (overrides --version)
  --port N           port on this machine (default: 9700, or the next free one)
  --listen ADDR      address to listen on (default: 127.0.0.1; 0.0.0.0 exposes
                     plain HTTP to your network: put a TLS proxy in front)
  --name NAME        container name (default: metomail)
  --volume NAME      data volume (default: the one it already uses, or
                     metomail-data)
  --runtime R        docker or podman (default: whichever is installed)
  --yes              do not ask; install Podman if no container runtime exists
  --no-browser       do not open a browser
  --uninstall        remove the container (your data volume stays)
  --purge            with --uninstall: delete the data volume too
  -h, --help         this text

Run it again to update metomail to the newest version.
EOF
}

say() { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
warn() { printf 'metomail: %s\n' "$*" >&2; }
die() { printf 'metomail: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

# Questions go to the terminal, not stdin: under `curl | sh` stdin is the script.
# The probe runs in a subshell: a failed redirection on ':' (a special
# built-in) ends a POSIX shell, so dash, BusyBox and bash --posix used to exit
# here without a word when there was no terminal.
ask() {
    [ "$YES" = 1 ] && return 0
    if ! (: </dev/tty) 2>/dev/null; then
        warn "$1 — no terminal to ask on; run again with --yes to allow it."
        return 1
    fi
    printf '%s [y/N] ' "$1" >/dev/tty
    read -r answer </dev/tty || return 1
    case "$answer" in y|Y|yes|YES|Yes) return 0 ;; *) return 1 ;; esac
}

as_root() {
    if [ "$(id -u)" = 0 ]; then "$@"
    elif have sudo; then sudo "$@"
    else die "need root for: $* (no sudo found)"
    fi
}

http_get() {
    if have curl; then curl -fsS --max-time 3 "$1"
    elif have wget; then wget -q -T 3 -O - "$1"
    else die "need curl or wget"
    fi
}

# True when nothing accepts connections on 127.0.0.1:$1.
port_free() {
    if have curl; then
        curl -s -o /dev/null --max-time 2 "http://127.0.0.1:$1/" 2>/dev/null
        [ $? -eq 7 ]
    else
        ! wget -q -T 2 -O /dev/null "http://127.0.0.1:$1/" 2>/dev/null && return 0
        return 1
    fi
}

rt() { $RT "$@"; }

# --- container runtime ---------------------------------------------------------

runtime_works() { $1 info >/dev/null 2>&1; }

wait_for_runtime() {
    i=0
    while [ $i -lt "$2" ]; do
        runtime_works "$1" && return 0
        sleep 2
        i=$((i + 2))
    done
    return 1
}

start_docker() {
    case "$OS" in
        Darwin)
            for app in Docker OrbStack; do
                if [ -d "/Applications/$app.app" ]; then
                    step "Starting $app"
                    open -a "$app" && wait_for_runtime docker 180 && return 0
                fi
            done
            if have colima; then
                step "Starting Colima"
                colima start && wait_for_runtime docker 120 && return 0
            fi
            ;;
        Linux)
            if docker info 2>&1 | grep -qi "permission denied"; then
                # Not in the docker group: run it through sudo instead.
                runtime_works "as_root docker" && { RT="as_root docker"; return 0; }
            fi
            if have systemctl && ask "Docker is installed but not running. Start it now?"; then
                as_root systemctl enable --now docker && wait_for_runtime docker 60 && return 0
            fi
            ;;
    esac
    return 1
}

start_podman() {
    [ "$OS" = Linux ] && return 1   # Podman needs no service on Linux.
    if ! podman machine inspect >/dev/null 2>&1; then
        step "Creating the Podman virtual machine (downloads about 1 GB, once)"
        podman machine init || return 1
    fi
    step "Starting the Podman virtual machine"
    podman machine start >/dev/null 2>&1 || true
    wait_for_runtime podman 120
}

install_podman() {
    case "$OS" in
        Darwin)
            have brew || die "no container runtime found. Install Docker Desktop
  (https://www.docker.com/products/docker-desktop/), OrbStack
  (https://orbstack.dev) or Homebrew (https://brew.sh), then run this again."
            ask "No Docker or Podman found. Install Podman with Homebrew?" ||
                die "a container runtime is needed; install Docker or Podman and run this again."
            step "Installing Podman"
            brew install podman
            ;;
        Linux)
            ask "No Docker or Podman found. Install Podman with your package manager (needs sudo)?" ||
                die "a container runtime is needed; install Docker or Podman and run this again."
            step "Installing Podman"
            if have apt-get; then as_root apt-get update -qq && as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq podman
            elif have dnf; then as_root dnf install -y -q podman
            elif have yum; then as_root yum install -y -q podman
            elif have zypper; then as_root zypper --non-interactive install podman
            elif have pacman; then as_root pacman -Sy --noconfirm --needed podman
            elif have apk; then as_root apk add --no-cache podman
            else die "no supported package manager found; install Docker or Podman yourself."
            fi
            ;;
    esac
    have podman || die "Podman was not installed."
}

find_runtime() {
    if [ -n "$RUNTIME" ]; then
        have "$RUNTIME" || die "$RUNTIME is not installed."
        candidates=$RUNTIME
    else
        candidates="docker podman"
    fi
    for c in $candidates; do
        if have "$c" && runtime_works "$c"; then RT=$c; return; fi
    done
    for c in $candidates; do
        if have "$c"; then
            RT=$c
            case "$c" in
                docker) start_docker && return ;;
                podman) start_podman && return ;;
            esac
        fi
    done
    if [ -n "$RUNTIME" ] || have docker || have podman; then
        die "the container runtime is installed but not running; start it and run this again."
    fi
    install_podman
    RT=podman
    runtime_works podman || start_podman || die "Podman does not start; see 'podman info'."
}

# Keep metomail running after a reboot or a new login.
autostart() {
    case "$RT" in
        *docker)
            if [ "$OS" = Linux ] && have systemctl && ! systemctl is-enabled docker >/dev/null 2>&1; then
                warn "Docker does not start at boot; 'sudo systemctl enable docker' fixes that."
            fi
            ;;
        podman)
            if [ "$OS" = Linux ]; then
                # Podman restarts containers with a restart policy through this unit.
                if [ "$(id -u)" = 0 ]; then
                    systemctl enable podman-restart.service >/dev/null 2>&1 || true
                else
                    systemctl --user enable podman-restart.service >/dev/null 2>&1 || true
                    loginctl enable-linger "$(id -un)" >/dev/null 2>&1 ||
                        warn "could not keep your user services running after logout ('loginctl enable-linger')."
                fi
            else
                agent="$HOME/Library/LaunchAgents/io.metomail.$NAME.plist"
                mkdir -p "$(dirname "$agent")"
                podman_bin=$(command -v podman)
                cat >"$agent" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>io.metomail.$NAME</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string><string>-c</string>
    <string>"$podman_bin" machine start; "$podman_bin" start "$NAME"</string>
  </array>
  <key>RunAtLoad</key><true/>
</dict>
</plist>
EOF
                launchctl unload "$agent" >/dev/null 2>&1 || true
                launchctl load "$agent" >/dev/null 2>&1 || true
            fi
            ;;
    esac
}

# --- install, update, uninstall ---------------------------------------------------

label() { rt inspect -f "{{ index .Config.Labels \"io.metomail.$1\" }}" "$NAME" 2>/dev/null || true; }

# Without --volume, keep using the volume the existing container has: an update
# or --purge after `--volume other` must not switch to (or delete) the default.
mounted_volume() {
    rt inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' \
        "$NAME" 2>/dev/null || true
}
keep_volume() {
    [ -z "$VOLUME" ] || return 0
    VOLUME=$(mounted_volume)
    case "$VOLUME" in ''|*[!A-Za-z0-9_.-]*) VOLUME=metomail-data ;; esac
}

choose_port() {
    if [ -n "$PORT" ]; then
        return
    fi
    previous=$(label port)
    case "$previous" in ''|*[!0-9]*) ;; *) PORT=$previous; return ;; esac
    p=9700
    while [ $p -lt 9800 ]; do
        if port_free $p; then PORT=$p; return; fi
        p=$((p + 1))
    done
    die "no free port between 9700 and 9799; choose one with --port."
}

open_browser() {
    [ "$OPEN_BROWSER" = 1 ] || return 1
    [ -n "${SSH_CONNECTION:-}" ] && return 1
    case "$OS" in
        Darwin) open "$1" >/dev/null 2>&1 ;;
        Linux)
            [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && have xdg-open || return 1
            xdg-open "$1" >/dev/null 2>&1 &
            ;;
    esac
}

uninstall() {
    find_runtime
    keep_volume
    if rt container inspect "$NAME" >/dev/null 2>&1; then
        step "Removing the container $NAME"
        rt rm -f "$NAME" >/dev/null
    else
        say "No container named $NAME."
    fi
    agent="$HOME/Library/LaunchAgents/io.metomail.$NAME.plist"
    if [ -f "$agent" ]; then
        launchctl unload "$agent" >/dev/null 2>&1 || true
        rm -f "$agent"
    fi
    if [ "$PURGE" = 1 ]; then
        if ask "Delete the volume $VOLUME with all mail, accounts and settings in it? This cannot be undone."; then
            rt volume rm "$VOLUME" >/dev/null && say "Deleted the volume $VOLUME."
        else
            say "Kept the volume $VOLUME."
        fi
    else
        say "Your data is still in the volume $VOLUME; --uninstall --purge deletes it."
    fi
}

install() {
    find_runtime
    say "Container runtime: $RT"
    [ -n "$IMAGE" ] || IMAGE="ghcr.io/merttokgozoglu/metomail:$VERSION"

    step "Getting $IMAGE"
    if ! rt pull "$IMAGE"; then
        rt image inspect "$IMAGE" >/dev/null 2>&1 || die "cannot download $IMAGE."
        warn "could not download $IMAGE; using the copy already on this machine."
    fi

    existing=0
    rt container inspect "$NAME" >/dev/null 2>&1 && existing=1
    keep_volume
    if [ "$existing" = 1 ] && [ -z "$PORT" ] && [ "$LISTEN" = 127.0.0.1 ]; then
        previous_listen=$(label listen)
        [ -n "$previous_listen" ] && LISTEN=$previous_listen
    fi
    choose_port

    if [ "$existing" = 1 ]; then
        running_image=$(rt inspect -f '{{.Image}}' "$NAME" 2>/dev/null || true)
        new_image=$(rt image inspect -f '{{.Id}}' "$IMAGE" 2>/dev/null || true)
        state=$(rt inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null || true)
        if [ -n "$new_image" ] && [ "$running_image" = "$new_image" ] && [ "$state" = true ] &&
            [ "$(label port)" = "$PORT" ] && [ "$(label listen)" = "$LISTEN" ] &&
            [ "$(mounted_volume)" = "$VOLUME" ]; then
            say "metomail is already up to date."
        else
            step "Updating metomail (your data stays in $VOLUME)"
            rt rm -f "$NAME" >/dev/null
            existing=0
        fi
    fi
    if [ "$existing" = 0 ]; then
        [ "$LISTEN" = 127.0.0.1 ] || [ "$LISTEN" = localhost ] ||
            warn "listening on $LISTEN: anyone who can reach it sees plain HTTP; put a TLS proxy in front (docs/deployment.md)."
        step "Starting metomail on $LISTEN:$PORT"
        rt run -d --name "$NAME" --restart unless-stopped \
            -p "$LISTEN:$PORT:9700" -v "$VOLUME:/data" \
            --label io.metomail.port="$PORT" --label io.metomail.listen="$LISTEN" \
            "$IMAGE" >/dev/null
    fi
    autostart

    case "$LISTEN" in 0.0.0.0|::|localhost) host=127.0.0.1 ;; *) host=$LISTEN ;; esac
    step "Waiting for metomail to answer"
    i=0
    until http_get "http://$host:$PORT/api/health" >/dev/null 2>&1; do
        i=$((i + 1))
        if [ $i -ge 60 ]; then
            rt logs --tail 30 "$NAME" >&2 || true
            die "metomail did not answer on $host:$PORT within two minutes (log above)."
        fi
        sleep 2
    done

    url="http://localhost:$PORT/"
    [ "$host" = 127.0.0.1 ] || url="http://$host:$PORT/"
    # The one-time setup code: `metomail setup-code` exits 3 once a password
    # is set. Images before that command (1.0.0) only print it in the log.
    code=""
    setup_state=0
    code=$(rt exec "$NAME" metomail setup-code 2>/dev/null) || setup_state=$?
    if [ "$setup_state" != 0 ] && [ "$setup_state" != 3 ]; then
        code=$(rt logs "$NAME" 2>&1 | sed -n '/setup code/,$p' |
            grep -E '^[[:space:]]+[A-Za-z0-9_-]{20,}[[:space:]]*$' | tail -n 1 | tr -d '[:space:]') || true
    fi
    [ "$setup_state" = 3 ] && code=""
    if [ -n "$code" ]; then setup_url="$url#setup=$code"; else setup_url=$url; fi

    step "metomail is running"
    if [ -n "$code" ]; then
        say "  Open:        $url"
        say "  Setup code:  $code   (choose your password with it)"
    else
        say "  Open:        $url   (sign in with your password)"
    fi
    if [ -n "${SSH_CONNECTION:-}" ] && [ "$host" = 127.0.0.1 ]; then
        say "  From your own computer:  ssh -L $PORT:127.0.0.1:$PORT $(id -un)@<this server>"
        say "  then open $url there."
    fi
    if open_browser "$setup_url"; then
        say "  Your browser is opening it now."
    fi
    say ""
    show=$(printf '%s' "$RT" | sed 's/^as_root /sudo /')
    say "  Update:      run this installer again"
    say "  Logs:        $show logs -f $NAME"
    say "  Password:    $show exec -it $NAME metomail set-password"
    # Under `curl | sh` there is no install.sh on disk to run again.
    if [ -f "$0" ] && grep -q 'metomail installer' "$0" 2>/dev/null; then
        again="sh $0"
    else
        again="curl -fsSL $SCRIPT_URL | sh -s --"
    fi
    say "  Remove:      $again --uninstall   (keeps your data)"
}

main() {
    SCRIPT_URL=https://github.com/merttokgozoglu/metomail/releases/latest/download/install.sh
    VERSION=${METOMAIL_VERSION:-latest}
    IMAGE=${METOMAIL_IMAGE:-}
    NAME=${METOMAIL_NAME:-metomail}
    VOLUME=${METOMAIL_VOLUME:-}   # default: the container's own, else metomail-data
    LISTEN=${METOMAIL_LISTEN:-127.0.0.1}
    PORT=${METOMAIL_PORT:-}
    RUNTIME=${METOMAIL_RUNTIME:-}
    YES=${METOMAIL_YES:-0}
    OPEN_BROWSER=1
    ACTION=install
    PURGE=0
    RT=""

    while [ $# -gt 0 ]; do
        case "$1" in
            --version) VERSION=${2:?--version needs a value}; shift ;;
            --image) IMAGE=${2:?--image needs a value}; shift ;;
            --port) PORT=${2:?--port needs a value}; shift ;;
            --listen) LISTEN=${2:?--listen needs a value}; shift ;;
            --name) NAME=${2:?--name needs a value}; shift ;;
            --volume) VOLUME=${2:?--volume needs a value}; shift ;;
            --runtime) RUNTIME=${2:?--runtime needs a value}; shift ;;
            -y|--yes) YES=1 ;;
            --no-browser) OPEN_BROWSER=0 ;;
            --uninstall) ACTION=uninstall ;;
            --purge) PURGE=1 ;;
            -h|--help) usage; exit 0 ;;
            *) usage >&2; die "unknown option: $1" ;;
        esac
        shift
    done

    case "$PORT" in
        '') ;;
        *[!0-9]*|0*) die "--port must be a number between 1 and 65535" ;;
        *) [ "$PORT" -le 65535 ] || die "--port must be a number between 1 and 65535" ;;
    esac
    case "$RUNTIME" in ''|docker|podman) ;; *) die "--runtime must be docker or podman" ;; esac
    case "$NAME$VOLUME" in *[!A-Za-z0-9_.-]*) die "--name and --volume may use letters, digits, '.', '_' and '-'" ;; esac
    case "$VERSION" in *[!A-Za-z0-9_.-]*) die "--version is a tag such as 1.0.0 or latest" ;; esac

    OS=$(uname -s)
    case "$OS" in
        Linux|Darwin) ;;
        MINGW*|MSYS*|CYGWIN*) die "on Windows, use install.ps1 in PowerShell." ;;
        *) die "unsupported system: $OS" ;;
    esac

    if [ "$ACTION" = uninstall ]; then uninstall; else install; fi
}

main "$@"
