param(
    [string]$Python = "python",
    [string]$OutputDir = ""
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
if (-not $OutputDir) {
    $OutputDir = Join-Path $Root "release\attendance-reminder-exe"
}
$Work = Join-Path $Root "build\pyinstaller"

if (Test-Path -LiteralPath $Work) { Remove-Item -LiteralPath $Work -Recurse -Force }
if (Test-Path -LiteralPath $OutputDir) { Remove-Item -LiteralPath $OutputDir -Recurse -Force }

& $Python -m PyInstaller `
    --noconfirm --clean --onefile --windowed `
    --name "FeishuAttendanceReminder" `
    --icon "$Root\assets\app.ico" `
    --add-data "$Root\config.example.json;." `
    --collect-all pystray `
    --hidden-import PIL._tkinter_finder `
    --distpath "$OutputDir" `
    --workpath "$Work" `
    --specpath "$Work" `
    "$Root\attendance_gui.py"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed: exit $LASTEXITCODE" }

Copy-Item -LiteralPath "$Root\config.example.json" -Destination "$OutputDir\config.example.json" -Force
Copy-Item -LiteralPath "$Root\README.md" -Destination "$OutputDir\README.md" -Force
Write-Host "Built: $OutputDir\FeishuAttendanceReminder.exe"
