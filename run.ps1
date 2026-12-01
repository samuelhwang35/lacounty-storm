# Start the LA County storm event dashboard and open it in your browser.
# First run creates a virtual environment (from ArcGIS Pro's Python if no other Python is found).
$ErrorActionPreference = "Stop"
$venv = Join-Path $env:USERPROFILE ".venvs\la-rain"   # short path: avoids Windows long-path errors
$py = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $py)) {
    $base = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $base) { $base = "C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe" }
    if (-not (Test-Path $base)) { throw "No Python found. Install Python 3.11+ or ArcGIS Pro." }
    & $base -m venv $venv
    & $py -m pip install --disable-pip-version-check -r (Join-Path $PSScriptRoot "requirements.txt")
}
Set-Location $PSScriptRoot
& $py -m larain @args
