# ClipGenius AI — 1-click dev start (Windows)
# Starts FastAPI (port 8000) + Vite (port 5173) side by side.
$ErrorActionPreference = "Stop"

# FFmpeg path (winget install location, added by installer)
$ffmpegDir = "$env:LOCALAPPDATA\Programs\ffmpeg\bin"
if (Test-Path $ffmpegDir) { $env:Path += ";$ffmpegDir" }

Write-Host "=== ClipGenius AI ===" -ForegroundColor Cyan

# 1) Backend
Write-Host "[1/2] Starting FastAPI on http://127.0.0.1:8000 ..." -ForegroundColor Yellow
Push-Location backend
if (-not (Test-Path ".venv")) { python -m venv .venv }
$py = if (Test-Path ".venv\Scripts\python.exe") { ".venv\Scripts\python.exe" } else { "python" }
& $py -m pip install -q -r requirements.txt
Start-Process -FilePath $py -ArgumentList "-m","uvicorn","app.main:app","--host","127.0.0.1","--port","8000" -WorkingDirectory (Get-Location)
Pop-Location

# 2) Frontend
Write-Host "[2/2] Starting Vite on http://localhost:5173 ..." -ForegroundColor Yellow
Push-Location frontend
if (-not (Test-Path "node_modules")) { npm.cmd install }
Start-Process -FilePath "npm.cmd" -ArgumentList "run","dev" -WorkingDirectory (Get-Location)
Pop-Location

Start-Sleep -Seconds 3
Write-Host "`nOpen http://localhost:5173 in your browser." -ForegroundColor Green
Write-Host "API docs: http://127.0.0.1:8000/docs" -ForegroundColor Green
Write-Host "Close both terminal windows to stop." -ForegroundColor DarkGray
