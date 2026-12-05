@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"
if not exist ".env" (
  echo Missing .env file. Copy .env.sandbox.example to .env and configure settings first.
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  py -3.12 -m venv .venv
  if errorlevel 1 goto failed
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 goto failed
)
findstr /r /i "^GIGACHAT_AUTH_KEY=..*" ".env" >nul 2>&1
if errorlevel 1 (
  findstr /i "127.0.0.1:11434 localhost:11434" ".env" >nul 2>&1
  if not errorlevel 1 (
    powershell -NoProfile -Command "try { Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2 | Out-Null } catch { if (Get-Command ollama -ErrorAction SilentlyContinue) { Start-Process ollama -ArgumentList 'serve' -WindowStyle Hidden; Start-Sleep -Seconds 4 } }"
  )
)
echo Open http://127.0.0.1:8000
".venv\Scripts\python.exe" -m uvicorn paydesk.web:create_app --factory --env-file .env --host 127.0.0.1 --port 8000 --no-access-log
if errorlevel 1 goto failed
exit /b 0
:failed
echo Sandbox launch failed. Check .env, local/orders.csv and LLM availability.
pause
exit /b 1
