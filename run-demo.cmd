@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  py -3.12 -m venv .venv
  if errorlevel 1 goto failed
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 goto failed
)
set "PAYDESK_MODE=demo"
set "PAYDESK_STORE_NAME=Платёжный разбор · Демо"
set "PAYDESK_ORDERS="
echo Open http://127.0.0.1:8000
".venv\Scripts\python.exe" -m uvicorn paydesk.web:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
if errorlevel 1 goto failed
exit /b 0
:failed
echo Launch failed. Check that Python 3.12 is available.
pause
exit /b 1
