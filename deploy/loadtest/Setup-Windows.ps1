$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
if (-not (Test-Path -LiteralPath '.venv\Scripts\python.exe')) {
    py -3 -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Cannot create venv. Install 64-bit Python 3.12 or 3.13 first.' }
}
& '.\.venv\Scripts\python.exe' -m pip install --only-binary=:all: 'locust==2.42.5'
if ($LASTEXITCODE -ne 0) { throw 'Locust installation failed. Keep the console output.' }
& '.\.venv\Scripts\python.exe' -m locust --version
if ($LASTEXITCODE -ne 0) { throw 'Locust verification failed.' }
