# Starts a Flamethrower RabbitMQ worker. Usage: .\Run-Worker.ps1 [ProjectPath] [WorkerId] [-Agent copilot|junie]
param(
    [string]$Project,
    [string]$WorkerId = "worker-$($env:COMPUTERNAME.ToLower())",
    [ValidateSet('copilot', 'junie')][string]$Agent = 'copilot'
)
$ErrorActionPreference = 'Stop'
if ($Project -in @('--rabbit', '-Rabbit') -or $WorkerId -in @('--rabbit', '-Rabbit') -or
        $args -contains '--rabbit' -or $args -contains '-Rabbit') {
    throw '--rabbit is available only in the UI startup script.'
}
$Agent = $Agent.ToLowerInvariant()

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

Write-Host "Starting $Agent worker '$WorkerId' for $Project"
Push-Location -LiteralPath $Project
try {
    & $venvPython -m flamethrower.rabbit_worker --worker-id $WorkerId --project $Project --agent $Agent
} finally {
    Pop-Location
}
