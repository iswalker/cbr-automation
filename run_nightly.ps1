# CBR rebate automation runner.
# Invoked by Windows Task Scheduler on workstation unlock (first unlock of the day).
# A date-stamp file prevents double-runs if the screen is locked/unlocked multiple times.
$ErrorActionPreference = "Continue"
Set-Location -Path $PSScriptRoot

$stampFile = Join-Path "$PSScriptRoot\logs" "last-run-date.txt"
$today     = (Get-Date).ToString("yyyy-MM-dd")

New-Item -ItemType Directory -Force -Path "$PSScriptRoot\logs" | Out-Null

if ((Test-Path $stampFile) -and ((Get-Content $stampFile -Raw).Trim() -eq $today)) {
    exit 0   # already ran today — unlock was not the first one
}

$today | Out-File -FilePath $stampFile -Encoding utf8 -NoNewline

$env:HEADLESS         = "true"
$env:PYTHONIOENCODING = "utf-8"

$log = Join-Path "$PSScriptRoot\logs" ("nightly-{0:yyyyMMdd}.log" -f (Get-Date))
"==== run {0:yyyy-MM-dd HH:mm:ss} ====" -f (Get-Date) | Out-File -FilePath $log -Append -Encoding utf8
& "$PSScriptRoot\.venv\Scripts\python.exe" -m src.main daily *>&1 | Out-File -FilePath $log -Append -Encoding utf8
"==== exit code $LASTEXITCODE ====" | Out-File -FilePath $log -Append -Encoding utf8
