param(
    [Parameter(Mandatory)][string]$SourceDng,
    [string]$Python = 'python.exe'
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$source = (Get-Item -LiteralPath $SourceDng -ErrorAction Stop).FullName
Push-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
try {
    & $Python -B -m scripts.replay_one $source
    $result = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $result
