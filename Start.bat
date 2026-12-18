@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PY=.venv\Scripts\python.exe"
if exist "%PY%" goto deps
where py >nul 2>nul
if errorlevel 1 (
  python -m venv .venv || goto fail
) else (
  py -3.12 -m venv .venv || goto fail
)
:deps
if exist ".venv\.pilot-ready" goto run
"%PY%" -m pip install -r requirements.txt || goto fail
type nul > ".venv\.pilot-ready"
:run
echo Open the local address printed below. Use Ctrl+C to stop.
"%PY%" -m app.launcher --headless
if errorlevel 1 goto fail
exit /b 0
:fail
echo Startup failed. Check Python 3.12, pip and the messages above.
pause
exit /b 1
