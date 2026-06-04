# Nightly runner for the CBR rebate automation.
# Invoked by Windows Task Scheduler at 2:00 AM. Runs the browser headless and
# appends all output to logs\nightly-<date>.log (UTF-8).
$ErrorActionPreference = "Continue"
Set-Location -Path $PSScriptRoot
$env:HEADLESS = "true"
$env:PYTHONIOENCODING = "utf-8"

New-Item -ItemType Directory -Force -Path "$PSScriptRoot\logs" | Out-Null
$log = Join-Path "$PSScriptRoot\logs" ("nightly-{0:yyyyMMdd}.log" -f (Get-Date))

"==== run {0:yyyy-MM-dd HH:mm:ss} ====" -f (Get-Date) | Out-File -FilePath $log -Append -Encoding utf8
& "$PSScriptRoot\.venv\Scripts\python.exe" -m src.main daily *>&1 | Out-File -FilePath $log -Append -Encoding utf8
"==== exit code $LASTEXITCODE ====" | Out-File -FilePath $log -Append -Encoding utf8
