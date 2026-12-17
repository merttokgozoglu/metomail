# metomail installer for Windows (PowerShell 5.1 or 7). Linux and macOS: install.sh.
#
#   irm https://github.com/merttokgozoglu/metomail/releases/latest/download/install.ps1 | iex
#
# With options:
#   & ([scriptblock]::Create((irm https://github.com/merttokgozoglu/metomail/releases/latest/download/install.ps1))) -Port 9800 -Yes
#
# Installs metomail as a container, or updates it when run again:
#   1. finds Docker Desktop or Podman, starting it if it is installed but not
#      running; with neither, installs Podman with winget (asks first; -Yes
#      to skip the question). Both need WSL 2.
#   2. pulls the image and runs it with a data volume, a restart policy and the
#      port on 127.0.0.1 only;
#   3. waits until it answers, then opens the browser on the setup page with
#      the one-time setup code filled in.
# Your mail and settings live in the volume and survive updates. Options can
# also be given as environment variables (METOMAIL_PORT=9800 ...).
#
# Everything is inside one function called on the last line, so a download cut
# short runs nothing.

function Install-Metomail {
    # The switches are read by the nested helper functions, which the analyzer
    # does not follow.
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSReviewUnusedParameter', '')]
    [CmdletBinding()]
    param(
        [string]$Version = $(if ($env:METOMAIL_VERSION) { $env:METOMAIL_VERSION } else { 'latest' }),
        [string]$Image = $env:METOMAIL_IMAGE,
        [string]$Port = $env:METOMAIL_PORT,
        [string]$Listen = $(if ($env:METOMAIL_LISTEN) { $env:METOMAIL_LISTEN } else { '127.0.0.1' }),
        [string]$Name = $(if ($env:METOMAIL_NAME) { $env:METOMAIL_NAME } else { 'metomail' }),
        [string]$Volume = $env:METOMAIL_VOLUME,
        [string]$Runtime = $env:METOMAIL_RUNTIME,
        [switch]$Yes = ($env:METOMAIL_YES -eq '1'),
        [switch]$NoBrowser,
        [switch]$Uninstall,
        [switch]$Purge,
        [switch]$Help
    )

    $ErrorActionPreference = 'Stop'
    Set-StrictMode -Version 2

    if ($Help) {
        Write-Output @'
Usage: install.ps1 [-Version TAG] [-Image REF] [-Port N] [-Listen ADDR] [-Name NAME]
                   [-Volume NAME] [-Runtime docker|podman] [-Yes] [-NoBrowser]
                   [-Uninstall [-Purge]]

  -Version    image version to install (default: latest)
  -Image      full image reference (overrides -Version)
  -Port       port on this machine (default: 9700, or the next free one)
  -Listen     address to listen on (default: 127.0.0.1)
  -Name       container name (default: metomail)
  -Volume     data volume (default: the one it already uses, or metomail-data)
  -Runtime    docker or podman (default: whichever is installed)
  -Yes        do not ask; install Podman if no container runtime exists
  -NoBrowser  do not open a browser
  -Uninstall  remove the container (your data volume stays); -Purge deletes it too

Run it again to update metomail to the newest version.
'@
        return
    }

    $onWindows = ($PSVersionTable.PSEdition -eq 'Desktop') -or ((Test-Path variable:IsWindows) -and $IsWindows)
    $onMac = (Test-Path variable:IsMacOS) -and $IsMacOS

    function Say([string]$Text) { Write-Host $Text }
    function Step([string]$Text) { Write-Host ''; Write-Host "==> $Text" }
    function Warn([string]$Text) { Write-Warning "metomail: $Text" }
    function Fail([string]$Text) { throw "metomail: $Text" }
    function Have([string]$Command) { [bool](Get-Command $Command -ErrorAction SilentlyContinue) }

    function Ask([string]$Question) {
        if ($Yes) { return $true }
        if (-not [Environment]::UserInteractive -or [Console]::IsInputRedirected) {
            Warn "$Question - no console to ask on; run again with -Yes to allow it."
            return $false
        }
        $answer = Read-Host "$Question [y/N]"
        return ($answer -match '^(y|yes)$')
    }

    # State shared by the helpers below. Not $script: variables: under
    # `irm | iex` that scope is the user's own session.
    $st = @{ Rt = ''; Code = 0 }

    # Runs a native command; returns its output and sets $st.Code.
    # (Windows PowerShell 5.1 turns native stderr into errors under 'Stop'.)
    function Native([string]$Command, [string[]]$Arguments) {
        if (-not (Have $Command)) { $st.Code = 127; return @() }
        $saved = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $output = & $Command @Arguments 2>&1 | ForEach-Object { "$_" }
            $st.Code = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $saved
        }
        return $output
    }

    function Rt([string[]]$Arguments) { Native $st.Rt $Arguments }

    function RuntimeWorks([string]$Command) {
        if (-not (Have $Command)) { return $false }
        $null = Native $Command @('info')
        return ($st.Code -eq 0)
    }

    function WaitForRuntime([string]$Command, [int]$Seconds) {
        $deadline = (Get-Date).AddSeconds($Seconds)
        while ((Get-Date) -lt $deadline) {
            if (RuntimeWorks $Command) { return $true }
            Start-Sleep -Seconds 2
        }
        return $false
    }

    function TestWsl {
        if (-not $onWindows) { return $true }
        $null = Native 'wsl.exe' @('--status')
        if ($st.Code -ne 0) {
            Fail ("WSL 2 is needed and not installed. In an administrator PowerShell run " +
                "'wsl --install', restart Windows, then run this again.")
        }
        return $true
    }

    function StartDocker {
        if ($onWindows) {
            $exe = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
            if (Test-Path $exe) {
                Step 'Starting Docker Desktop'
                Start-Process $exe
                return (WaitForRuntime 'docker' 180)
            }
        } elseif ($onMac) {
            Step 'Starting Docker Desktop'
            $null = Native 'open' @('-a', 'Docker')
            return (WaitForRuntime 'docker' 180)
        }
        return $false
    }

    function StartPodman {
        if (-not ($onWindows -or $onMac)) { return $false }
        $null = TestWsl
        $null = Native 'podman' @('machine', 'inspect')
        if ($st.Code -ne 0) {
            Step 'Creating the Podman virtual machine (downloads about 1 GB, once)'
            $null = Native 'podman' @('machine', 'init')
            if ($st.Code -ne 0) { return $false }
        }
        Step 'Starting the Podman virtual machine'
        $null = Native 'podman' @('machine', 'start')
        return (WaitForRuntime 'podman' 120)
    }

    function InstallPodman {
        if (-not $onWindows) { Fail 'no container runtime found; on Linux and macOS use install.sh.' }
        if (-not (Have 'winget')) {
            Fail ('no container runtime found and no winget to install one. Install Docker Desktop ' +
                '(https://www.docker.com/products/docker-desktop/) or Podman (https://podman.io), then run this again.')
        }
        $null = TestWsl
        if (-not (Ask 'No Docker or Podman found. Install Podman with winget?')) {
            Fail 'a container runtime is needed; install Docker Desktop or Podman and run this again.'
        }
        Step 'Installing Podman'
        $null = Native 'winget' @('install', '--exact', '--id', 'RedHat.Podman', '--silent',
            '--accept-source-agreements', '--accept-package-agreements')
        if ($st.Code -ne 0) { Fail 'winget could not install Podman.' }
        # winget changes PATH for new processes only.
        $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
            [Environment]::GetEnvironmentVariable('Path', 'User')
        if (-not (Have 'podman')) { Fail 'Podman was installed but is not on PATH yet; open a new PowerShell and run this again.' }
    }

    function FindRuntime {
        if ($Runtime) {
            if ($Runtime -notin @('docker', 'podman')) { Fail '-Runtime must be docker or podman' }
            $candidates = @($Runtime)
        } else {
            $candidates = @('docker', 'podman')
        }
        foreach ($c in $candidates) {
            if (RuntimeWorks $c) { $st.Rt = $c; return }
        }
        foreach ($c in $candidates) {
            if (Have $c) {
                $st.Rt = $c
                if ($c -eq 'docker' -and (StartDocker)) { return }
                if ($c -eq 'podman' -and (StartPodman)) { return }
            }
        }
        if ($Runtime -or (Have 'docker') -or (Have 'podman')) {
            Fail 'the container runtime is installed but not running; start it and run this again.'
        }
        InstallPodman
        $st.Rt = 'podman'
        if (-not (RuntimeWorks 'podman') -and -not (StartPodman)) {
            Fail "Podman does not start; see 'podman info'."
        }
    }

    function Label([string]$Key) {
        # A Go raw string (backticks), not double quotes: Windows PowerShell 5.1
        # does not escape double quotes inside arguments to native programs.
        $out = Rt @('inspect', '-f', ('{{ index .Config.Labels `io.metomail.' + $Key + '` }}'), $Name)
        if ($st.Code -ne 0) { return '' }
        return (($out | Select-Object -First 1) -as [string]).Trim()
    }

    function MountedVolume {
        $out = Rt @('inspect', '-f', '{{range .Mounts}}{{if eq .Destination `/data`}}{{.Name}}{{end}}{{end}}', $Name)
        if ($st.Code -ne 0) { return '' }
        return (($out | Select-Object -First 1) -as [string]).Trim()
    }

    # Without -Volume, keep using the volume the existing container has: an
    # update or -Purge after `-Volume other` must not switch to (or delete) the
    # default one.
    function KeepVolume {
        if ($Volume) { return $Volume }
        $used = MountedVolume
        if ($used -match '^[A-Za-z0-9_.-]+$') { return $used }
        return 'metomail-data'
    }

    function PortFree([int]$Number) {
        $client = New-Object System.Net.Sockets.TcpClient
        try {
            $attempt = $client.BeginConnect('127.0.0.1', $Number, $null, $null)
            if ($attempt.AsyncWaitHandle.WaitOne(500) -and $client.Connected) { return $false }
            return $true
        } catch {
            return $true
        } finally {
            $client.Close()
        }
    }

    function Healthy([string]$Url) {
        try {
            $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3
            return ($r.StatusCode -eq 200)
        } catch {
            return $false
        }
    }

    function Autostart {
        if ($st.Rt -ne 'podman' -or -not $onWindows) { return }
        # Podman's machine does not start with Windows; Docker Desktop has its own setting.
        $podmanExe = (Get-Command podman).Source
        $action = New-ScheduledTaskAction -Execute 'cmd.exe' `
            -Argument "/c `"`"$podmanExe`" machine start & `"$podmanExe`" start $Name`""
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
        try {
            Register-ScheduledTask -TaskName "metomail-$Name" -Action $action -Trigger $trigger -Force | Out-Null
        } catch {
            Warn "could not register the logon task that starts Podman ($($_.Exception.Message))."
        }
    }

    function OpenBrowser([string]$Url) {
        if ($NoBrowser) { return $false }
        try {
            if ($onWindows) { Start-Process $Url }
            elseif ($onMac) { $null = Native 'open' @($Url) }
            elseif ($env:DISPLAY -or $env:WAYLAND_DISPLAY) { $null = Native 'xdg-open' @($Url) }
            else { return $false }
            return $true
        } catch {
            return $false
        }
    }

    # --- checks ---------------------------------------------------------------
    if ($Port -and -not ($Port -match '^[1-9][0-9]{0,4}$' -and [int]$Port -le 65535)) {
        Fail '-Port must be a number between 1 and 65535'
    }
    if (($Name + $Volume) -notmatch '^[A-Za-z0-9_.-]+$') { Fail "-Name and -Volume may use letters, digits, '.', '_' and '-'" }
    if ($Version -notmatch '^[A-Za-z0-9_.-]+$') { Fail '-Version is a tag such as 1.0.0 or latest' }

    $st.Rt = ''
    $st.Code = 0
    FindRuntime
    Say "Container runtime: $($st.Rt)"

    # --- uninstall ------------------------------------------------------------
    if ($Uninstall) {
        $Volume = KeepVolume
        $null = Rt @('container', 'inspect', $Name)
        if ($st.Code -eq 0) {
            Step "Removing the container $Name"
            $null = Rt @('rm', '-f', $Name)
        } else {
            Say "No container named $Name."
        }
        if ($onWindows) { Unregister-ScheduledTask -TaskName "metomail-$Name" -Confirm:$false -ErrorAction SilentlyContinue }
        if ($Purge) {
            if (Ask "Delete the volume $Volume with all mail, accounts and settings in it? This cannot be undone.") {
                $null = Rt @('volume', 'rm', $Volume)
                if ($st.Code -eq 0) { Say "Deleted the volume $Volume." }
            } else {
                Say "Kept the volume $Volume."
            }
        } else {
            Say "Your data is still in the volume $Volume; -Uninstall -Purge deletes it."
        }
        return
    }

    # --- install or update ----------------------------------------------------
    if (-not $Image) { $Image = "ghcr.io/merttokgozoglu/metomail:$Version" }
    Step "Getting $Image"
    $null = Rt @('pull', $Image)
    if ($st.Code -ne 0) {
        $null = Rt @('image', 'inspect', $Image)
        if ($st.Code -ne 0) { Fail "cannot download $Image." }
        Warn "could not download $Image; using the copy already on this machine."
    }

    $null = Rt @('container', 'inspect', $Name)
    $existing = ($st.Code -eq 0)
    $Volume = KeepVolume
    if ($existing -and -not $Port -and $Listen -eq '127.0.0.1') {
        $previousListen = Label 'listen'
        if ($previousListen) { $Listen = $previousListen }
    }
    if (-not $Port) {
        $previous = Label 'port'
        if ($previous -match '^[0-9]+$') {
            $Port = $previous
        } else {
            for ($p = 9700; $p -lt 9800; $p++) {
                if (PortFree $p) { $Port = "$p"; break }
            }
            if (-not $Port) { Fail 'no free port between 9700 and 9799; choose one with -Port.' }
        }
    }

    if ($existing) {
        $running = ((Rt @('inspect', '-f', '{{.Image}}', $Name)) | Select-Object -First 1)
        $latest = ((Rt @('image', 'inspect', '-f', '{{.Id}}', $Image)) | Select-Object -First 1)
        $state = ((Rt @('inspect', '-f', '{{.State.Running}}', $Name)) | Select-Object -First 1)
        if ($latest -and $running -eq $latest -and $state -eq 'true' -and
            (Label 'port') -eq $Port -and (Label 'listen') -eq $Listen -and (MountedVolume) -eq $Volume) {
            Say 'metomail is already up to date.'
        } else {
            Step "Updating metomail (your data stays in $Volume)"
            $null = Rt @('rm', '-f', $Name)
            $existing = $false
        }
    }
    if (-not $existing) {
        if ($Listen -notin @('127.0.0.1', 'localhost')) {
            Warn "listening on ${Listen}: anyone who can reach it sees plain HTTP; put a TLS proxy in front (docs/deployment.md)."
        }
        Step "Starting metomail on ${Listen}:$Port"
        $out = Rt @('run', '-d', '--name', $Name, '--restart', 'unless-stopped',
            '-p', "${Listen}:${Port}:9700", '-v', "${Volume}:/data",
            '--label', "io.metomail.port=$Port", '--label', "io.metomail.listen=$Listen", $Image)
        if ($st.Code -ne 0) { Fail ("could not start the container: " + ($out -join ' ')) }
    }
    Autostart

    if ($Listen -in @('0.0.0.0', '::', 'localhost')) { $hostName = '127.0.0.1' } else { $hostName = $Listen }
    Step 'Waiting for metomail to answer'
    $deadline = (Get-Date).AddSeconds(120)
    while (-not (Healthy "http://${hostName}:$Port/api/health")) {
        if ((Get-Date) -gt $deadline) {
            Rt @('logs', '--tail', '30', $Name) | Write-Host
            Fail "metomail did not answer on ${hostName}:$Port within two minutes (log above)."
        }
        Start-Sleep -Seconds 2
    }

    if ($hostName -eq '127.0.0.1') { $url = "http://localhost:$Port/" } else { $url = "http://${hostName}:$Port/" }
    # The one-time setup code: `metomail setup-code` exits 3 once a password is
    # set. Images before that command (1.0.0) only print it in the log.
    $code = ((Rt @('exec', $Name, 'metomail', 'setup-code')) | Select-Object -Last 1)
    $setupState = $st.Code
    if ($setupState -ne 0 -and $setupState -ne 3) {
        $log = (Rt @('logs', $Name)) -join "`n"
        $found = [regex]::Matches($log, '(?m)^\s+([A-Za-z0-9_-]{20,})\s*$')
        if ($found.Count -gt 0) { $code = $found[$found.Count - 1].Groups[1].Value } else { $code = '' }
    }
    if ($setupState -eq 3 -or -not ($code -match '^[A-Za-z0-9_-]{8,64}$')) { $code = '' }
    if ($code) { $setupUrl = "$url#setup=$code" } else { $setupUrl = $url }

    Step 'metomail is running'
    if ($code) {
        Say "  Open:        $url"
        Say "  Setup code:  $code   (choose your password with it)"
    } else {
        Say "  Open:        $url   (sign in with your password)"
    }
    if (OpenBrowser $setupUrl) { Say '  Your browser is opening it now.' }
    Say ''
    Say '  Update:      run this installer again'
    Say "  Logs:        $($st.Rt) logs -f $Name"
    Say "  Password:    $($st.Rt) exec -it $Name metomail set-password"
    # Under `irm | iex` there is no install.ps1 on disk to run again.
    if ($PSCommandPath) {
        $again = "& '$PSCommandPath'"
    } else {
        $again = '& ([scriptblock]::Create((irm https://github.com/merttokgozoglu/metomail/releases/latest/download/install.ps1)))'
    }
    Say "  Remove:      $again -Uninstall   (keeps your data)"
}

Install-Metomail @args
