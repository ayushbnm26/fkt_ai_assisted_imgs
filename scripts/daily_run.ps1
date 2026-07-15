param(
    [string]$Config = "config.toml"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$ConfigCandidate = if ([System.IO.Path]::IsPathRooted($Config)) {
    $Config
}
else {
    Join-Path $ProjectRoot $Config
}

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Virtual-environment Python was not found: $Python"
}
if (-not (Test-Path -LiteralPath $ConfigCandidate -PathType Leaf)) {
    throw "Configuration file was not found: $ConfigCandidate"
}
$ConfigPath = (Resolve-Path -LiteralPath $ConfigCandidate).Path

Push-Location $ProjectRoot
try {
    & $Python -m flipkart_ai_assisted --config $ConfigPath daily-run --full-run --confirm-full-run
    if ($LASTEXITCODE -ne 0) {
        throw "Daily run exited with code $LASTEXITCODE"
    }
    & $Python -m flipkart_ai_assisted --config $ConfigPath validate-output
    if ($LASTEXITCODE -ne 0) {
        throw "Output validation exited with code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}
