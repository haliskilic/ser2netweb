@echo off
REM ser2netweb launcher for Windows.
REM Requires Python 3.10+ on PATH (as "python" or "py").
setlocal

cd /d "%~dp0"

REM Detect the interpreter by running each candidate: a "python" on PATH may be Windows'
REM Microsoft Store placeholder, which only prints a hint, or older than 3.10, while the
REM "py" launcher has a newer one. "call": a "python" that is a batch file (pyenv-win)
REM would not come back without it. NOTE: do NOT test %errorlevel% inside an
REM if(...)else(...) block — it is expanded when the block is parsed, not when it runs.
REM Use "&& set" + "if not defined" instead.
set "PY="
call python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set "PY=python"
if not defined PY call py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set "PY=py -3"
if not defined PY (
    echo [ser2netweb] Python 3.10+ was not found on PATH ^(python or py^).
    echo            Install it from https://www.python.org/downloads/ and re-run.
    pause
    exit /b 1
)

%PY% ser2netweb.py %*
if errorlevel 1 pause
endlocal
