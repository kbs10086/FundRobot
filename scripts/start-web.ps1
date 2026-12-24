<#
.SYNOPSIS
Starts the local Fund Shadow Web workbench.

.DESCRIPTION
Runs `python -m fund_shadow web` from the repository root. The server keeps
running in the foreground until you press Ctrl+C or close this window. Data is
stored in SQLite, so stopping and restarting the server does not remove runs,
versions or reports; only the in-memory task history is cleared.

The script sets PYTHONPATH to the repository's `src` directory, checks that the
chosen Python has the project dependencies installed, and refuses to start if
the requested port is already in use.

.PARAMETER Python
Python executable to use. When omitted, the script tries candidates from PATH
and common local installs and picks the first one that can import the project
dependencies.

.PARAMETER ListenHost
Address to bind (default 127.0.0.1). Binding to 0.0.0.0 exposes the UI to the
local network; the workbench has no login, so only do this on a trusted network.

.PARAMETER Port
Port to listen on (default 8765).

.PARAMETER DataDir
Research data directory. When omitted, the CLI default is used
(./var or FUND_SHADOW_DATA_DIR from .env).

.PARAMETER DemoDataDir
Offline demo data directory. When omitted, the CLI default is used
(./var/smoke).

.PARAMETER Open
Open the workbench in the default browser after startup.

.EXAMPLE
.\scripts\start-web.ps1

.EXAMPLE
.\scripts\start-web.ps1 -Port 8770 -Open
#>
[CmdletBinding()]
param(
    [string]$Python = "",
    [string]$ListenHost = "127.0.0.1",
    [ValidateRange(1, 65535)]
    [int]$Port = 8765,
    [string]$DataDir = "",
    [string]$DemoDataDir = "",
    [switch]$Open
)

$ErrorActionPreference = "Stop"

$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$srcDir = Join-Path $projectRoot "src"

if (-not (Test-Path -LiteralPath (Join-Path $srcDir "fund_shadow"))) {
    Write-Host "Cannot find src\fund_shadow next to this script." -ForegroundColor Red
    exit 1
}

function Test-PortBindable {
    param(
        [string]$HostName,
        [int]$PortNumber
    )

    $address = $null
    if (-not [System.Net.IPAddress]::TryParse($HostName, [ref]$address)) {
        if ($HostName -ieq "localhost") {
            $address = [System.Net.IPAddress]::Loopback
        } else {
            $addresses = [System.Net.Dns]::GetHostAddresses($HostName)
            $address = $addresses |
                Where-Object { $_.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork } |
                Select-Object -First 1
            if ($null -eq $address) {
                $address = $addresses | Select-Object -First 1
            }
        }
    }
    if ($null -eq $address) {
        return $false
    }

    $listener = New-Object System.Net.Sockets.TcpListener -ArgumentList $address, $PortNumber
    try {
        $listener.ExclusiveAddressUse = $true
        $listener.Start()
        return $true
    } catch {
        return $false
    } finally {
        try {
            $listener.Stop()
        } catch {
            # Listener did not start; nothing to stop.
        }
    }
}

if (-not (Test-PortBindable -HostName $ListenHost -PortNumber $Port)) {
    Write-Host "Port $Port is already in use or cannot be bound on $ListenHost." -ForegroundColor Yellow
    Write-Host "Stop the existing server or choose another port with -Port."
    exit 1
}

function Test-PythonDependencies {
    param([string]$Exe)

    if ([string]::IsNullOrWhiteSpace($Exe)) {
        return $false
    }
    $command = Get-Command -Name $Exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $command) {
        return $false
    }

    $oldPythonPath = $env:PYTHONPATH
    try {
        if ([string]::IsNullOrEmpty($oldPythonPath)) {
            $env:PYTHONPATH = $srcDir
        } else {
            $env:PYTHONPATH = "$srcDir;$oldPythonPath"
        }
        & $Exe -c "import pydantic, typer, rich, dotenv, akshare" *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    } finally {
        if ($null -eq $oldPythonPath) {
            Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
        } else {
            $env:PYTHONPATH = $oldPythonPath
        }
    }
}

$candidates = New-Object System.Collections.Generic.List[string]
if (-not [string]::IsNullOrWhiteSpace($Python)) {
    $candidates.Add($Python)
} else {
    if (-not [string]::IsNullOrWhiteSpace($env:FUND_SHADOW_PYTHON)) {
        $candidates.Add($env:FUND_SHADOW_PYTHON)
    }
    foreach ($name in @("python", "python3")) {
        $command = Get-Command -Name $name -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($null -ne $command) {
            $candidates.Add($command.Source)
        }
    }
    $commonPaths = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe"),
        "C:\Anaconda\python.exe",
        "C:\ProgramData\Anaconda3\python.exe"
    )
    foreach ($path in $commonPaths) {
        if (Test-Path -LiteralPath $path) {
            $candidates.Add($path)
        }
    }
}

$selectedPython = $null
$seen = New-Object System.Collections.Generic.HashSet[string] ([System.StringComparer]::OrdinalIgnoreCase)
foreach ($candidate in $candidates) {
    if ([string]::IsNullOrWhiteSpace($candidate)) {
        continue
    }
    if (-not $seen.Add($candidate)) {
        continue
    }
    if (Test-PythonDependencies -Exe $candidate) {
        $selectedPython = $candidate
        break
    }
}

if ($null -eq $selectedPython) {
    Write-Host "No usable Python was found." -ForegroundColor Red
    Write-Host "Install the project in the Python environment you want to use:" -ForegroundColor Yellow
    Write-Host "  python -m pip install -e ."
    Write-Host "or rerun this script with an explicit interpreter:"
    Write-Host "  .\scripts\start-web.ps1 -Python 'C:\path\to\python.exe'"
    exit 1
}

function Resolve-ProjectPath {
    param([string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) {
        return ""
    }
    if ([System.IO.Path]::IsPathRooted($Value)) {
        return [System.IO.Path]::GetFullPath($Value)
    }
    return [System.IO.Path]::GetFullPath((Join-Path $projectRoot $Value))
}

$resolvedDataDir = Resolve-ProjectPath $DataDir
$resolvedDemoDir = Resolve-ProjectPath $DemoDataDir

$arguments = @("-m", "fund_shadow", "web", "--host", $ListenHost, "--port", "$Port")
if ($resolvedDataDir) {
    $arguments += @("--data-dir", $resolvedDataDir)
}
if ($resolvedDemoDir) {
    $arguments += @("--demo-data-dir", $resolvedDemoDir)
}
if ($Open) {
    $arguments += "--open"
}

if ([string]::IsNullOrEmpty($env:PYTHONPATH)) {
    $env:PYTHONPATH = $srcDir
} else {
    $env:PYTHONPATH = "$srcDir;$env:PYTHONPATH"
}
Set-Location -LiteralPath $projectRoot

$displayHost = if ($ListenHost -in @("0.0.0.0", "::")) { "127.0.0.1" } else { $ListenHost }
$dataLabel = if ($resolvedDataDir) { $resolvedDataDir } else { "default (./var or FUND_SHADOW_DATA_DIR)" }
$demoLabel = if ($resolvedDemoDir) { $resolvedDemoDir } else { "default (./var/smoke)" }
Write-Host "Fund Shadow Web workbench" -ForegroundColor Cyan
Write-Host "  Project : $projectRoot"
Write-Host "  Python  : $selectedPython"
Write-Host "  URL     : http://${displayHost}:$Port/"
Write-Host "  Data    : $dataLabel"
Write-Host "  Demo    : $demoLabel"
Write-Host "  Stop    : press Ctrl+C or close this window"
Write-Host ""
if ($ListenHost -notin @("127.0.0.1", "localhost", "::1")) {
    Write-Host "Warning: the workbench has no login. Avoid exposing it to untrusted networks." -ForegroundColor Yellow
    Write-Host ""
}

& $selectedPython @arguments
exit $LASTEXITCODE
