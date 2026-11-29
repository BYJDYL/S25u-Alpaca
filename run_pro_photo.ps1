param(
    [string]$Python = 'python.exe',
    [ValidateScript({ [double]::IsFinite($_) -and $_ -gt 0 })][double]$ExposureSeconds = 1,
    [string]$Serial,
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$')][string]$RequestId = 'bench-pro-photo-001',
    [string]$RemoteDir = '/sdcard/DCIM/Camera',
    [switch]$InspectOnly
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$root = Split-Path -Parent $PSScriptRoot
$slot = Join-Path $root "captures\pro-photo\$RequestId"
if (!$InspectOnly -and (Test-Path -LiteralPath $slot)) {
    throw "This request already has a capture slot. Check $slot before requesting another shot."
}

Push-Location -LiteralPath $root
try {
    if (!$Serial) {
        $configured = @(& $Python -B -c 'from scripts.adb import ADB_PATH; print(ADB_PATH)')
        if ($LASTEXITCODE -ne 0 -or $configured.Count -ne 1) {
            throw 'Could not read the ADB executable path from the scripts package.'
        }
        $adbTool = ([string]$configured[0]).Trim()
        if (!$adbTool -or !(Test-Path -LiteralPath $adbTool -PathType Leaf)) {
            throw 'The configured adb.exe is unavailable.'
        }
        $rows = @(& $adbTool devices -l)
        if ($LASTEXITCODE -ne 0) { throw 'Could not list the attached ADB devices.' }
        $phones = @(foreach ($row in $rows) {
            if ($row -match '^\s*(\S+)\s+device\s+.*\bmodel:SM[_-]S938B\b') {
                $candidate = $Matches[1]
                if ($candidate -match '(?i)\._adb-tls-connect\._tcp\.?$|:\d+$') { $candidate }
            }
        })
        if ($phones.Count -ne 1) {
            throw "Found $($phones.Count) matching wireless S25 Ultra transports. Check adb devices -l and pass the intended connected row using -Serial."
        }
        $Serial = $phones[0]
    }

    & $Python -B -m scripts.pro_photo inspect --serial $Serial --remote-dir $RemoteDir
    if ($LASTEXITCODE -ne 0) { throw 'Phone inspection stopped. Report the diagnostic above.' }
    if ($InspectOnly) { return }
    $seconds = $ExposureSeconds.ToString('G', [Globalization.CultureInfo]::InvariantCulture)
    Write-Host "Check stock Pro Photo, 1x and RAW on the phone. Set your ISO, focus and $seconds s shutter."
    if ((Read-Host 'Type SHOOT for one photo, or press Enter to finish inspection') -cne 'SHOOT') {
        Write-Host 'Inspection complete.'
        return
    }
    & $Python -B -m scripts.pro_photo capture --serial $Serial --request-id $RequestId --exposure-s $seconds --remote-dir $RemoteDir
    if ($LASTEXITCODE -ne 0) { throw "Capture stopped. Check the message and the receipt in $slot if present." }
} finally {
    Pop-Location
}
