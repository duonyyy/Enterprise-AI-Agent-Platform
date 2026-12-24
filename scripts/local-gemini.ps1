param(
    [ValidateSet('start', 'stop', 'status')]
    [string]$Command = 'start'
)

$ErrorActionPreference = 'Stop'
$taskRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$taskData = Join-Path $taskRoot 'artifacts/local-gemini'
$taskPython = Join-Path $taskRoot '.venv/Scripts/python.exe'
Set-Location $taskRoot

function Invoke-LocalPython([string[]]$Arguments) {
    & $taskPython @Arguments
    if ($LASTEXITCODE -ne 0) { throw 'Local Gemini command failed. Inspect artifacts/local-gemini logs.' }
}

function Read-LocalStatus {
    $statusPath = Join-Path $taskData 'host-status.json'
    if (Test-Path $statusPath) {
        return Get-Content -LiteralPath $statusPath -Raw | ConvertFrom-Json
    }
    return $null
}

if ($Command -eq 'status') {
    Invoke-LocalPython -Arguments @('scripts/local_gemini.py', 'status')
    Read-LocalStatus | Format-List
    exit
}
if ($Command -eq 'stop') {
    Invoke-LocalPython -Arguments @('scripts/local_gemini.py', 'stop')
    $deadline = (Get-Date).AddSeconds(30)
    do {
        $status = Read-LocalStatus
        if (-not $status -or $status.phase -eq 'stopped') { break }
        Start-Sleep -Seconds 1
    } while ((Get-Date) -lt $deadline)
    if ($status -and $status.phase -ne 'stopped') { throw 'Applications have not stopped yet.' }
    docker --context desktop-linux compose --env-file "$taskData/compose.env" -f infra/compose/docker-compose.gemini-local.yml stop
    if ($LASTEXITCODE -ne 0) { throw 'Stopping the dedicated infrastructure failed.' }
    Write-Host 'Stopped Gemini local. Data and remaining budget are preserved.'
    exit
}

$statePath = Join-Path $taskData 'state.json'
if (-not (Test-Path $statePath) -or -not (Get-Content $statePath -Raw | ConvertFrom-Json).provisioned) {
    throw 'This launcher requires the provisioned local workspace in artifacts/local-gemini.'
}
$status = Read-LocalStatus
$supervisor = if ($status -and $status.supervisor_pid) {
    Get-Process -Id $status.supervisor_pid -ErrorAction SilentlyContinue
}
if (-not $supervisor) {
    Invoke-LocalPython -Arguments @('scripts/local_gemini.py', 'infra')
    $deadline = (Get-Date).AddMinutes(2)
    do {
        try {
            $response = Invoke-WebRequest 'http://127.0.0.1:18080/realms/enterprise-local/.well-known/openid-configuration' -UseBasicParsing -TimeoutSec 3
            if ($response.StatusCode -eq 200) { break }
        } catch { }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    if (-not $response -or $response.StatusCode -ne 200) { throw 'Local sign-in service is not ready.' }
    Start-Process -FilePath $taskPython -ArgumentList @('scripts/local_gemini.py', 'serve') -WorkingDirectory $taskRoot -WindowStyle Hidden -RedirectStandardOutput "$taskData/supervisor.log" -RedirectStandardError "$taskData/supervisor.err.log"
}
$deadline = (Get-Date).AddMinutes(3)
do {
    $status = Read-LocalStatus
    if ($status -and $status.phase -eq 'ready') {
        try {
            $response = Invoke-WebRequest 'http://127.0.0.1:8001/health/ready' -UseBasicParsing -TimeoutSec 3
            if ($response.StatusCode -eq 200) {
                Write-Host "Ready: $($status.url)"
                Write-Host "Login: local-owner. Password: $taskData/LOGIN.txt"
                exit
            }
        } catch { }
    }
    Start-Sleep -Seconds 2
} while ((Get-Date) -lt $deadline)
throw 'Local startup did not complete. Inspect artifacts/local-gemini/supervisor.err.log and component logs.'
