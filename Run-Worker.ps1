# Starts a Flamethrower RabbitMQ worker. Usage: .\Run-Worker.ps1 [ProjectPath] [WorkerId]
param([string]$Project, [string]$WorkerId = "worker-$($env:COMPUTERNAME.ToLower())")
$ErrorActionPreference = 'Stop'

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

$connectionFile = Join-Path $root '.amqpconnection'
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

Write-Host "Starting worker '$WorkerId' for $Project"
& $venvPython -m flamethrower.rabbit_worker --worker-id $WorkerId --project $Project
