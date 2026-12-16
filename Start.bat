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
"%PY%" tools\init_env.py || goto fail
echo Open http://127.0.0.1:8000/ - user admin, password in .env
"%PY%" -m uvicorn app.main:app --host 127.0.0.1 --port 8000
if errorlevel 1 goto fail
exit /b 0
:fail
echo Startup failed. Check Python 3.12, pip and the messages above.
pause
exit /b 1
