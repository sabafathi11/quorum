# Start the Quorum server on Windows. The PowerShell twin of run.sh.
#
# Two things differ from the shell script and neither is cosmetic: a Windows
# venv puts the interpreter at `.venv\Scripts\python.exe` rather than
# `.venv/bin/python`, and there is no system numpy to inherit, so the venv has
# to be a real install of this package. See the Windows block in README.md.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Error "no .venv at $py - see README.md (Setup -> On Windows)"
    exit 1
}

# Action recognition crops track frames with Pillow on the annotation server.
# Check the complete runtime before starting so an older venv gets a useful fix.
& $py -c "import fastapi, uvicorn, numpy, PIL" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Error "Quorum dependencies are missing. Install them with: .venv\Scripts\pip install -e ."
    exit 1
}

# ffmpeg is a soft dependency everywhere else in this codebase, but on a laptop
# that is building captures from video files it is the difference between the
# whole path working and every Build refusing. Say so once, here, rather than
# leaving it to a toast four clicks later.
if (-not (Get-Command ffprobe -ErrorAction SilentlyContinue)) {
    Write-Warning "ffprobe is not on PATH - capture building, video preparation and still frames will refuse. Install with: winget install Gyan.FFmpeg"
}
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Warning "ffmpeg is not on PATH - video preparation, SAM and action recognition cannot extract frames. Install with: winget install Gyan.FFmpeg"
}

& $py -m quorum serve @args
exit $LASTEXITCODE
