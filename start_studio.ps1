<#
.SYNOPSIS
Starts audiobook-studio services: the local Web Studio on port 8080 and, when
requested, the Alexandria and Audiobookshelf Docker containers on WSL2.

.DESCRIPTION
Root-relative and idempotent. The Web Studio runs detached from the project's
.venv, writes data\studio_web.pid and is considered ready only after
http://127.0.0.1:8080/api/health returns HTTP 200. Docker services are pinned by
a hidden, project-scoped WSL keepalive so containers stay up.

.PARAMETER Service
all (default), web, alexandria or abs.

.EXAMPLE
.\start_studio.ps1
.\start_studio.ps1 -Service web
#>
[CmdletBinding()]
param(
    [ValidateSet('all', 'web', 'alexandria', 'abs')]
    [string]$Service = 'all'
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$root = $PSScriptRoot
$distro = 'Ubuntu'
$wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
$python = Join-Path $root '.venv\Scripts\python.exe'
$webHost = '127.0.0.1'
$webPort = 8080
$webBase = "http://${webHost}:${webPort}"
$pidFile = Join-Path $root 'data\studio_web.pid'
$webOutLog = Join-Path $root 'data\studio_web.out.log'
$webErrLog = Join-Path $root 'data\studio_web.err.log'

$apps = [ordered]@{
    alexandria = @{ Dir = 'alexandria'; Files = @('docker-compose.yml', 'docker-compose.local.yml'); Port = 4200 }
    abs        = @{ Dir = 'abs'; Files = @('docker-compose.yml', 'docker-compose.wsl.yml'); Port = 13378 }
}
$dockerNames = if ($Service -in @('alexandria', 'abs')) { @($Service) } elseif ($Service -eq 'all') { @('alexandria', 'abs') } else { @() }
$startWeb = $Service -in @('all', 'web')

function Get-WslRoot {
    if ($root -notmatch '^([A-Za-z]):\\(.+)$') {
        throw "Project root must be on a local Windows drive, got: $root"
    }
    '/mnt/{0}/{1}' -f $matches[1].ToLowerInvariant(), ($matches[2] -replace '\\', '/')
}

function Test-AppDeployment {
    param([string]$Name)
    $app = $apps[$Name]
    $dir = Join-Path $root $app.Dir
    $missing = @($app.Files | Where-Object { -not (Test-Path -LiteralPath (Join-Path $dir $_)) })
    return $missing.Count -eq 0
}

function Get-PinArguments {
    '-d {0} --cd "{1}" -- /usr/bin/sleep 2147483647' -f $distro, (Get-WslRoot)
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

function Test-Health {
    try {
        $response = Invoke-WebRequest -Uri "$webBase/api/health" -UseBasicParsing -TimeoutSec 3
        return $response.StatusCode -eq 200
    }
    catch {
        return $false
    }
}

function Wait-Health {
    param([int]$Seconds = 60)
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        if (Test-Health) { return $true }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    return $false
}

function Show-WebLogs {
    foreach ($path in @($webErrLog, $webOutLog)) {
        if (Test-Path -LiteralPath $path) {
            $tail = Get-Content -LiteralPath $path -Tail 20 -ErrorAction SilentlyContinue
            if ($tail) {
                Write-Host "--- $path (tail) ---"
                $tail | ForEach-Object { Write-Host $_ }
            }
        }
    }
}

function Start-WebStudio {
    if (-not (Test-Path -LiteralPath $python)) {
        throw "Python venv not found: $python. Create it with: python -m venv .venv; .venv\Scripts\pip install -e ."
    }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $pidFile) | Out-Null

    if (Test-Path -LiteralPath $pidFile) {
        $tracked = ([string](Get-Content -LiteralPath $pidFile -Raw)).Trim()
        if ($tracked -match '^[0-9]+$') {
            $process = Get-StudioProcess -ProcessId ([int]$tracked)
            if ($process) {
                if (Wait-Health -Seconds 10) {
                    Write-Host "[web] already running (pid $($process.ProcessId))"
                    return
                }
                throw "Web Studio pid $($process.ProcessId) is running but /api/health did not return 200. Run .\stop_studio.ps1 -Service web."
            }
        }
        Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
    }

    $owner = Get-PortOwner
    if ($owner -gt 0) {
        $process = Get-StudioProcess -ProcessId $owner
        if (-not $process) {
            throw "Port $webPort is already in use by pid $owner, which is not studio.server. Free the port and retry."
        }
        if (-not (Wait-Health -Seconds 30)) {
            throw "studio.server pid $owner owns port $webPort but /api/health did not return 200. Run .\stop_studio.ps1 -Service web."
        }
        Set-Content -LiteralPath $pidFile -Value $owner -Encoding ascii
        Write-Host "[web] already running (pid $owner)"
        return
    }

    $process = Start-Process -FilePath $python `
        -ArgumentList @('-m', 'studio.server', '--host', $webHost, '--port', "$webPort") `
        -WorkingDirectory $root -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $webOutLog -RedirectStandardError $webErrLog
    Set-Content -LiteralPath $pidFile -Value $process.Id -Encoding ascii
    Write-Host "[web] starting (pid $($process.Id))"

    if (-not (Wait-Health -Seconds 60)) {
        $running = Get-Process -Id $process.Id -ErrorAction SilentlyContinue
        if ($running) {
            Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
        }
        Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
        Show-WebLogs
        throw "Web Studio did not answer $webBase/api/health within 60s."
    }
    Write-Host "[web] ready $webBase/api/health (pid $($process.Id))"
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

function Wait-Http {
    param([int]$Port, [int]$Seconds = 120)
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        try {
            $response = Invoke-WebRequest -Uri "http://localhost:$Port/" -UseBasicParsing -TimeoutSec 5
            if ($response.StatusCode -eq 200) { return }
        }
        catch {
        }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    throw "http://localhost:$Port/ did not return HTTP 200"
}

Write-Host "audiobook-studio start ($Service) from $root"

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

if ($startWeb) {
    Start-WebStudio
}

if ($dockerNames.Count -gt 0) {
    $pin = Get-PinArguments
    $pinProcesses = @(Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($pin) })
    if ($pinProcesses.Count -eq 0) {
        Start-Process -FilePath $wsl -ArgumentList $pin -WindowStyle Hidden
        for ($attempt = 0; $attempt -lt 20; $attempt++) {
            Start-Sleep -Milliseconds 250
            $pinProcesses = @(Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" |
                Where-Object { $_.CommandLine -and $_.CommandLine.Contains($pin) })
            if ($pinProcesses.Count -gt 0) { break }
        }
        if ($pinProcesses.Count -eq 0) {
            throw 'WSL keepalive did not start'
        }
        Write-Host "[keepalive] started (pid $($pinProcesses[0].ProcessId))"
    }
    else {
        Write-Host "[keepalive] running (pid $($pinProcesses[0].ProcessId))"
    }

    foreach ($name in $dockerNames) {
        Invoke-Compose -Name $name -Arguments @('up', '-d')
        Wait-Http -Port $apps[$name].Port
        Write-Host "[ok] $name http://localhost:$($apps[$name].Port)/"
    }
}

Write-Host ''
Write-Host 'Audiobook Studio is running:'
if ($Service -in @('all', 'web')) {
    Write-Host "  Web 工坊:        http://localhost:$webPort"
}
if ($Service -in @('all', 'alexandria')) {
    Write-Host '  Alexandria:      http://localhost:4200'
}
if ($Service -in @('all', 'abs')) {
    Write-Host '  Audiobookshelf:  http://localhost:13378'
}
Write-Host ''
Write-Host 'Stop with .\stop_studio.ps1.'
