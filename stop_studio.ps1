<#
.SYNOPSIS
Stops audiobook-studio services: the PID-tracked Web Studio and, when requested,
the Alexandria and Audiobookshelf Docker containers, freeing GPU and RAM.

.DESCRIPTION
Without -Service all, only the requested service is stopped. The Web Studio is
stopped only when its pid file or port 8080 points at a studio.server process;
unrelated processes are never killed. Compose stop keeps containers and
bind-mounted data. The project-scoped WSL keepalive is stopped only by
-Service all.

.PARAMETER Service
all (default), web, alexandria or abs.

.EXAMPLE
.\stop_studio.ps1
.\stop_studio.ps1 -Service web
#>
[CmdletBinding()]
param(
    [ValidateSet('all', 'web', 'alexandria', 'abs')]
    [string]$Service = 'all'
)

$ErrorActionPreference = 'Stop'

$root = $PSScriptRoot
$distro = 'Ubuntu'
$wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
$webPort = 8080
$pidFile = Join-Path $root 'data\studio_web.pid'

$apps = [ordered]@{
    alexandria = @{ Dir = 'alexandria'; Files = @('docker-compose.yml', 'docker-compose.local.yml') }
    abs        = @{ Dir = 'abs'; Files = @('docker-compose.yml', 'docker-compose.wsl.yml') }
}
$dockerNames = if ($Service -in @('alexandria', 'abs')) { @($Service) } elseif ($Service -eq 'all') { @('alexandria', 'abs') } else { @() }
$stopWeb = $Service -in @('all', 'web')

function Get-WslRoot {
    if ($root -notmatch '^([A-Za-z]):\\(.+)$') {
        throw "Project root must be on a local Windows drive, got: $root"
    }
    '/mnt/{0}/{1}' -f $matches[1].ToLowerInvariant(), ($matches[2] -replace '\\', '/')
}

function Get-PinArguments {
    '-d {0} --cd "{1}" -- /usr/bin/sleep 2147483647' -f $distro, (Get-WslRoot)
}

function Test-AppDeployment {
    param([string]$Name)
    $app = $apps[$Name]
    $dir = Join-Path $root $app.Dir
    $missing = @($app.Files | Where-Object { -not (Test-Path -LiteralPath (Join-Path $dir $_)) })
    return $missing.Count -eq 0
}

function Get-StudioProcess {
    param([int]$ProcessId)
    $process = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction SilentlyContinue
    if ($process -and $process.CommandLine -and $process.CommandLine.Contains('studio.server')) {
        return $process
    }
    return $null
}

function Get-PortOwner {
    try {
        $connection = Get-NetTCPConnection -LocalPort $webPort -State Listen -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($connection) { return [int]$connection.OwningProcess }
    }
    catch {
    }
    return 0
}

function Stop-WebStudio {
    $targets = @{}

    if (Test-Path -LiteralPath $pidFile) {
        $tracked = ([string](Get-Content -LiteralPath $pidFile -Raw)).Trim()
        if ($tracked -match '^[0-9]+$') {
            $process = Get-StudioProcess -ProcessId ([int]$tracked)
            if ($process) {
                $targets[[int]$process.ProcessId] = $process
            }
            else {
                Write-Host "[web] pid $tracked is stale or not studio.server; ignoring it"
            }
        }
    }

    $owner = Get-PortOwner
    if ($owner -gt 0) {
        $process = Get-StudioProcess -ProcessId $owner
        if ($process) {
            $targets[[int]$process.ProcessId] = $process
        }
        else {
            Write-Host "[web] port $webPort is held by pid $owner, which is not studio.server; leaving it alone"
        }
    }

    if ($targets.Count -eq 0) {
        Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
        Write-Host '[web] not running'
        return
    }

    foreach ($processId in $targets.Keys) {
        Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
    }
    $deadline = (Get-Date).AddSeconds(10)
    do {
        $alive = @($targets.Keys | Where-Object { Get-Process -Id $_ -ErrorAction SilentlyContinue })
        if ($alive.Count -eq 0) { break }
        Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $deadline)

    if ($alive.Count -gt 0) {
        throw "Web Studio process(es) still running: $($alive -join ', ')"
    }
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue

    $owner = Get-PortOwner
    if ($owner -gt 0) {
        throw "Port $webPort is still in use by pid $owner after stopping the Web Studio."
    }
    Write-Host "[web] stopped (pids $(@($targets.Keys) -join ', '))"
}

function Invoke-Compose {
    param([string]$Name, [string[]]$Arguments)
    $app = $apps[$Name]
    $dir = Join-Path $root $app.Dir
    $command = @('--cd', ((Get-WslRoot).TrimEnd('/') + '/' + $app.Dir), '--', 'docker', 'compose')
    foreach ($file in $app.Files) {
        $path = Join-Path $dir $file
        if (-not (Test-Path -LiteralPath $path)) {
            throw "Missing compose file: $path"
        }
        $command += @('-f', $file)
    }
    $command += $Arguments
    & $wsl -d $distro @command
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose $($Arguments -join ' ') failed for $Name (exit $LASTEXITCODE)"
    }
}

Write-Host "audiobook-studio stop ($Service) from $root"

if ($Service -eq 'all') {
    $dockerNames = @($dockerNames | Where-Object {
        if (Test-AppDeployment $_) {
            $true
        }
        else {
            Write-Host "[skip] $_ (no compose deployment under $($apps[$_].Dir)\)"
            $false
        }
    })
}

if ($stopWeb) {
    Stop-WebStudio
}

foreach ($name in $dockerNames) {
    Invoke-Compose -Name $name -Arguments @('stop')
    Write-Host "[ok] $name stopped"
}

if ($Service -eq 'all') {
    $pin = Get-PinArguments
    $pinProcesses = @(Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($pin) })
    if ($pinProcesses.Count -eq 0) {
        Write-Host '[keepalive] not running'
    }
    else {
        foreach ($process in $pinProcesses) {
            Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
        }
        Start-Sleep -Milliseconds 500
        if (@(Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" |
                Where-Object { $_.CommandLine -and $_.CommandLine.Contains($pin) }).Count -gt 0) {
            throw 'Project keepalive is still running'
        }
        Write-Host "[keepalive] stopped (pids $(($pinProcesses | ForEach-Object { $_.ProcessId }) -join ', '))"
    }
}

$stoppedNames = @()
if ($stopWeb) { $stoppedNames += 'web' }
$stoppedNames += $dockerNames
if ($stoppedNames.Count -eq 0) { $stoppedNames = @($Service) }
Write-Host "Stopped $($stoppedNames -join ', '); containers and data retained."
