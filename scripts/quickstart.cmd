@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Only this project is installed. No global shell or MCP settings are edited.
set "VIRTUAL_ENV="
set "UV_PROJECT="
set "UV_ACTIVE="
set "UV_PROJECT_ENVIRONMENT="
set "UV_CONFIG_FILE="
set "PYTHONPATH="
set "PYTHONHOME="
set "CIV_MCP_FAIR_PLAY=1"
set "ROOT=%~dp0.."
if /i "%~1"=="--check" goto check
if /i "%~1"=="--offline" set "UV_OFFLINE=1"
for %%U in (uv.exe) do set "BOOTSTRAP_UV=%%~$PATH:U"
if not defined BOOTSTRAP_UV (
    echo uv.exe was not found on PATH. Install uv and reopen the terminal. 1>&2
    echo https://docs.astral.sh/uv/getting-started/installation/ 1>&2
    set "RESULT=1"
    goto done
)
"%BOOTSTRAP_UV%" run --no-project --no-config --no-env-file --python 3.12 -- python -I -B -X utf8 "%~dp0setup_turns.py" %*
set "RESULT=%ERRORLEVEL%"
goto done
:check
if not exist "%ROOT%\.venv\Scripts\python.exe" (
    echo This copy is not installed. Run scripts\quickstart.cmd first. 1>&2
    exit /b 1
)
"%ROOT%\.venv\Scripts\python.exe" -I -B -X utf8 "%~dp0setup_turns.py" %*
set "RESULT=%ERRORLEVEL%"
:done
if "%~1"=="" pause
exit /b %RESULT%
