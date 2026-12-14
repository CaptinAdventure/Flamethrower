# Starts the Flamethrower launcher UI plus a worker for the same project; the worker stops when the UI exits. Usage: .\Run-FlamethrowerUI.ps1 [ProjectPath] [-Rabbit]
param([switch]$Rabbit)
$ErrorActionPreference = 'Stop'

$Project = $null
for ($i = 0; $i -lt $args.Count; $i++) {
    $argument = $args[$i]
    if ($argument -eq '--rabbit') {
        $Rabbit = $true
    } elseif ($argument -eq '-Project') {
        $i++
        if ($i -ge $args.Count -or $Project) { throw 'Invalid -Project argument.' }
        $Project = $args[$i]
    } elseif ($argument.StartsWith('-') -or $Project) {
        throw "Unexpected argument: $argument"
    } else {
        $Project = $argument
    }
}
$root = $PSScriptRoot
if (-not $Project) { $Project = (Get-Location).Path }
$Project = (Resolve-Path -LiteralPath $Project).Path

$venvPython = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPython)) {
    Write-Host 'Creating virtual environment...'
    python -m venv (Join-Path $root '.venv')
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the virtual environment.' }
}
& $venvPython -c 'import flamethrower, aio_pika, acp' 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Installing Flamethrower into the virtual environment...'
    & $venvPython -m pip install -e $root
    if ($LASTEXITCODE -ne 0) { throw 'pip install failed.' }
}

function Test-ReparsePoint([string]$Path) {
    (Test-Path -LiteralPath $Path) -and
        ((Get-Item -LiteralPath $Path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)
}
$storage = Join-Path $Project '.flamethrower'
if (Test-ReparsePoint $storage) { throw "Refusing symlinked storage directory: $storage" }
New-Item -ItemType Directory -Force -Path $storage | Out-Null
$ignoreFile = Join-Path $storage '.gitignore'
if (-not (Test-Path -LiteralPath $ignoreFile)) {
    [IO.File]::WriteAllText($ignoreFile, "*`n")
}
$connectionFile = Join-Path $storage '.amqpconnection'
if (Test-ReparsePoint $connectionFile) { throw "Refusing symlinked connection file: $connectionFile" }
$legacyConnectionFile = Join-Path $Project '.amqpconnection'
if (-not (Test-Path -LiteralPath $connectionFile) -and (Test-Path -LiteralPath $legacyConnectionFile -PathType Leaf) -and
        -not (Test-ReparsePoint $legacyConnectionFile)) {
    Move-Item -LiteralPath $legacyConnectionFile -Destination $connectionFile
}
if ($Rabbit) {
    & $venvPython -m flamethrower.local_rabbit --project $Project
    if ($LASTEXITCODE -ne 0) { throw 'Local RabbitMQ setup failed.' }
}
$url = $null
if (Test-Path $connectionFile) { $url = (Get-Content -LiteralPath $connectionFile -Raw).Trim() }
while ($url -notmatch '^amqps?://') {
    $url = (Read-Host 'RabbitMQ connection string (amqp://user:password@host:5672/vhost)').Trim()
    if ($url -match '^amqps?://') {
        Set-Content -LiteralPath $connectionFile -Value $url -NoNewline
    } else {
        Write-Warning 'The connection string must start with amqp:// or amqps://'
    }
}
$env:FLAMETHROWER_RABBITMQ_URL = $url

$launcher = Join-Path $root '.venv\Scripts\flamethrower.exe'
Write-Host "Applying database migrations for $Project"
& $launcher $Project --migrate-only
if ($LASTEXITCODE -ne 0) { throw 'Database migrations failed; Flamethrower was not started.' }

$workerId = "worker-$($env:COMPUTERNAME.ToLower())"
Write-Host "Starting worker '$workerId' for $Project"
$worker = Start-Process -FilePath $venvPython -NoNewWindow -PassThru -WorkingDirectory $Project -ArgumentList @(
    '-m', 'flamethrower.rabbit_worker', '--worker-id', $workerId, '--project', "`"$Project`"")
Push-Location -LiteralPath $Project
try {
    Write-Host "Starting launcher for $Project"
    & $launcher $Project --lan
} finally {
    Pop-Location
    if ($worker -and -not $worker.HasExited) { Stop-Process -Id $worker.Id }
}
