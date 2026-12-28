# Run only the pinned, no-cloud Qwen acceptance cases. Never pull models.
$ErrorActionPreference = 'Stop'
$server = $null
$previous = @{}
$values = @{
    OLLAMA_HOST = '127.0.0.1:11537'
    OLLAMA_CONTEXT_LENGTH = '8192'
    OLLAMA_NO_CLOUD = '1'
    RUN_LOCAL_QWEN_CONTEXT = '1'
}
Push-Location (Join-Path $PSScriptRoot '../..')
try {
    foreach ($name in $values.Keys) {
        $previous[$name] = [Environment]::GetEnvironmentVariable($name)
        [Environment]::SetEnvironmentVariable($name, $values[$name])
    }
    if (-not (Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 11537 -State Listen -ErrorAction SilentlyContinue)) {
        $server = Start-Process -FilePath (Get-Command ollama.exe).Source -ArgumentList 'serve' -PassThru -WindowStyle Hidden
        Start-Sleep -Seconds 3
        if ($server.HasExited) { throw 'Cannot start isolated Ollama on port 11537' }
    }
    & .venv/Scripts/python.exe -B -m pytest -q -s tests/integration/knowledge/compaction/test_local_qwen_context.py --tb=short
    if ($LASTEXITCODE -ne 0) { throw 'Local Qwen context checks failed' }
} finally {
    if ($server -and -not $server.HasExited) { Stop-Process -InputObject $server }
    foreach ($name in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name])
    }
    Pop-Location
}
