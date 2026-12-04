# Tailscale auto installer for Windows compute nodes (PowerShell 5.1+)
#
# Usage (run in an elevated PowerShell):
#   powershell -NoProfile -ExecutionPolicy Bypass -File install-tailscale.ps1 `
#     -AuthKey tskey-xxxx -NodeName node-c -Seed a-host
#
# Parameters:
#   -AuthKey <key>      one-time auth key (env KB_TS_AUTHKEY also works)
#   -NodeName <name>    node name, default computer name (env KB_NODE_NAME)
#   -Seed <host|ip>     A's tailnet name or 100.x address, verified after join
#   -LoginServer <url>  self-hosted control server (Headscale), optional
#   -Check              diagnose only, no install and no join
#   -NoInstall          do not install, join only
#   -Force              run "tailscale up" again even if already logged in
#
# Exit codes: 0 ok; 2 privilege/unsupported; 3 missing auth key;
#             4 install failed; 5 join failed; 6 cannot reach A
#
# This file is intentionally ASCII-only: Windows PowerShell 5.1 mis-decodes
# UTF-8 scripts without BOM, and this script may be served inline.

param(
    [string]$AuthKey = $env:KB_TS_AUTHKEY,
    [string]$NodeName = $env:KB_NODE_NAME,
    [string]$Seed = $env:KB_SEED_HOST,
    [string]$LoginServer = "",
    [switch]$Check,
    [switch]$NoInstall,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Say  { param([string]$m) Write-Host $m }
function Ok   { param([string]$m) Write-Host ("[OK] " + $m) -ForegroundColor Green }
function Warn { param([string]$m) Write-Host ("[WARN] " + $m) -ForegroundColor Yellow }
function Fail { param([string]$m, [int]$code = 1) Write-Host ("[FAIL] " + $m) -ForegroundColor Red; exit $code }

Say "================ Tailscale installer (Windows) ================"

# ---------- architecture ----------
$arch = $env:PROCESSOR_ARCHITECTURE
if ($arch -eq "ARM64") { $archName = "arm64" } elseif ($arch -eq "x86") { $archName = "386" } else { $archName = "amd64" }
Say ("OS: Windows " + [Environment]::OSVersion.Version + "  arch: " + $archName)
if ($archName -eq "386") { Warn "32-bit Windows is not supported by current Tailscale builds." }

# ---------- privilege ----------
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin -and -not $Check) {
    if ($MyInvocation.MyCommand.Path) {
        $argList = @(
            "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", ('"' + $MyInvocation.MyCommand.Path + '"')
        )
        if ($AuthKey)     { $argList += @("-AuthKey", $AuthKey) }
        if ($NodeName)    { $argList += @("-NodeName", $NodeName) }
        if ($Seed)        { $argList += @("-Seed", $Seed) }
        if ($LoginServer) { $argList += @("-LoginServer", $LoginServer) }
        if ($NoInstall)   { $argList += "-NoInstall" }
        if ($Force)       { $argList += "-Force" }
        Say "Requesting administrator privileges (UAC)..."
        try {
            Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList $argList | Out-Null
        } catch {
            Fail "Elevation was cancelled. Reopen PowerShell as Administrator and run again." 2
        }
        exit 0
    }
    Fail "Please run this script as Administrator." 2
}

# ---------- proxy / VPN hints ----------
$proxyNames = @()
foreach ($n in @("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")) {
    if ([Environment]::GetEnvironmentVariable($n)) { $proxyNames += $n }
}
if ($proxyNames.Count -gt 0) {
    Warn ("Proxy variables detected: " + ($proxyNames -join ", "))
    Warn "Downloads keep using the system proxy; Tailscale data plane bypasses it."
}
$proxies = Get-Process -ErrorAction SilentlyContinue | Where-Object {
    $_.ProcessName -match "clash|surge|sing-box|v2ray|xray|proxifier"
}
if ($proxies) {
    Warn ("Proxy/VPN process detected: " + (($proxies | Select-Object -ExpandProperty ProcessName -Unique) -join ", "))
    Warn "If TUN/enhanced mode is on, add 100.64.0.0/10 and A's LAN subnet to the DIRECT list,"
    Warn "otherwise Tailscale may connect but 8899/3306 still fail."
}
$tunAdapters = Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object {
    $_.InterfaceDescription -match "TAP|TUN|WireGuard|Clash|wintun"
}
if ($tunAdapters) {
    Warn ("Virtual tunnel adapters found: " + (($tunAdapters | Select-Object -ExpandProperty Name) -join ", "))
}

# ---------- locate / install ----------
$Ts = Join-Path $env:ProgramFiles "Tailscale\tailscale.exe"
if (-not (Test-Path $Ts)) {
    if ($Check)  { Fail "Tailscale is not installed (check-only mode, nothing changed)." 4 }
    if ($NoInstall) { Fail "Tailscale is not installed (no-install mode)." 4 }

    Say "Tailscale not found. Installing..."
    $installed = $false

    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Say "Trying winget (Tailscale.Tailscale)..."
        try {
            & winget install --id Tailscale.Tailscale -e --silent `
                --accept-package-agreements --accept-source-agreements | Out-Host
        } catch {
            Warn ("winget failed: " + $_.Exception.Message)
        }
        for ($i = 0; $i -lt 60 -and -not (Test-Path $Ts); $i++) { Start-Sleep -Seconds 2 }
        if (Test-Path $Ts) { $installed = $true }
    }

    if (-not $installed) {
        Say "Falling back to the official installer (about 1.4 MB)..."
        $url = "https://pkgs.tailscale.com/stable/tailscale-setup-latest.exe"
        $out = Join-Path $env:TEMP "tailscale-setup-latest.exe"
        try {
            Invoke-WebRequest -Uri $url -OutFile $out -UseBasicParsing
        } catch {
            Fail ("Download failed: " + $_.Exception.Message + " (check network/proxy)") 4
        }
        $p = Start-Process -FilePath $out -ArgumentList "/quiet" -Wait -PassThru
        if ($p.ExitCode -ne 0) { Fail ("Installer exited with code " + $p.ExitCode) 4 }
        Start-Sleep -Seconds 3
        if (-not (Test-Path $Ts)) { Fail "Installed but tailscale.exe was not found." 4 }
        $installed = $true
    }
}

if (-not (Test-Path $Ts)) { Fail "tailscale.exe not found after installation." 4 }
Ok ("Tailscale installed: " + $Ts)

# Make sure the service is running.
try {
    $svc = Get-Service -Name "Tailscale" -ErrorAction SilentlyContinue
    if ($svc -and $svc.Status -ne "Running") { Start-Service -Name "Tailscale" }
} catch {
    Warn ("Could not start the Tailscale service automatically: " + $_.Exception.Message)
}
for ($i = 0; $i -lt 15; $i++) {
    $svc = Get-Service -Name "Tailscale" -ErrorAction SilentlyContinue
    if ($svc -and $svc.Status -eq "Running") { break }
    Start-Sleep -Seconds 2
}

# Tailscale does not use HTTP proxies for its 100.x data plane.
$savedProxy = @{}
foreach ($n in @("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")) {
    $savedProxy[$n] = [Environment]::GetEnvironmentVariable($n)
    [Environment]::SetEnvironmentVariable($n, $null)
}
$env:NO_PROXY = "100.64.0.0/10,localhost,127.0.0.1,::1"

function Get-BackendState {
    try {
        $raw = (& $Ts status --json 2>$null | Out-String)
        if ($raw -match '"BackendState"\s*:\s*"([^"]+)"') { return $matches[1] }
    } catch {}
    return ""
}
function Get-TailnetIp {
    try {
        $ip = (& $Ts ip -4 2>$null | Select-Object -First 1)
        if ($ip) { return $ip.ToString().Trim() }
    } catch {}
    return ""
}

$state = Get-BackendState
$ip = Get-TailnetIp
Say ("Current state: BackendState=" + $state + "  TailnetIP=" + $ip)

if ($Check) {
    if ($Seed -and $ip) {
        & $Ts ping -c 1 $Seed | Out-Null
        if ($LASTEXITCODE -eq 0) { Ok ("A is reachable: " + $Seed) }
        else { Warn ("Cannot reach A (" + $Seed + "): check A online, same tailnet, proxy TUN rules.") }
    }
    Say "Check finished (nothing installed or changed)."
    exit 0
}

# ---------- join ----------
if ($state -eq "Running" -and $ip -and -not $Force) {
    Ok "Already logged in. Skipping join (use -Force to re-join)."
} else {
    if (-not $AuthKey) {
        Write-Host ""
        Write-Host "Missing auth key. Generate a one-time key on A:" -ForegroundColor Red
        Write-Host "  https://login.tailscale.com/admin/settings/keys"
        Write-Host "  Generate auth key -> Ephemeral/Reusable as needed -> copy"
        Write-Host ""
        Write-Host "Then rerun:"
        Write-Host "  powershell -NoProfile -ExecutionPolicy Bypass -File install-tailscale.ps1 -AuthKey tskey-xxxx -NodeName node-c -Seed a-host"
        Write-Host ""
        exit 3
    }
    if (-not $NodeName) {
        $NodeName = $env:COMPUTERNAME
        $NodeName = ($NodeName -replace "[^A-Za-z0-9._-]", "-")
    }
    Say ("Joining Tailscale as node: " + $NodeName)
    $upArgs = @("up", ("--authkey=" + $AuthKey), ("--hostname=" + $NodeName), "--accept-routes=false")
    if ($LoginServer) { $upArgs += ("--login-server=" + $LoginServer) }
    & $Ts @upArgs
    if ($LASTEXITCODE -ne 0) {
        Fail "tailscale up failed: check that the auth key is valid and belongs to the same tailnet." 5
    }
    for ($i = 0; $i -lt 30; $i++) {
        $ip = Get-TailnetIp
        if ($ip) { break }
        Start-Sleep -Seconds 2
    }
    if (-not $ip) { Fail "Joined but no 100.x address was assigned. Check Tailscale service/status." 5 }
    Ok ("Joined Tailscale, Tailnet IP: " + $ip)
}

# ---------- verify A ----------
if ($Seed) {
    Say ("Verifying reachability to A (" + $Seed + ")...")
    $reached = $false
    for ($i = 0; $i -lt 10; $i++) {
        & $Ts ping -c 1 $Seed | Out-Null
        if ($LASTEXITCODE -eq 0) { $reached = $true; break }
        Start-Sleep -Seconds 2
    }
    if ($reached) {
        Ok ("A is reachable inside the tailnet: " + $Seed)
    } else {
        Warn ("Cannot ping A (" + $Seed + ").")
        Warn "1) Is A online and Tailscale connected?"
        Warn "2) Are both machines in the same tailnet?"
        Warn "3) Is a proxy TUN hijacking 100.64.0.0/10? Add it to the DIRECT list."
        Warn "4) Does A's firewall allow the Tailscale subnet?"
        exit 6
    }
}

# restore proxy variables for this process (not persisted)
foreach ($n in $savedProxy.Keys) {
    if ($savedProxy[$n]) { [Environment]::SetEnvironmentVariable($n, $savedProxy[$n]) }
}

Say ""
Ok "Tailscale is ready."
Say ("   Node: " + $NodeName)
Say ("   Tailnet IP: " + $ip)
if ($LoginServer) { Say ("   Control server: " + $LoginServer) }
Say ""
Say "Next: run the compute-node join command on A (it delivers MySQL/Redis env and starts the Worker)."
