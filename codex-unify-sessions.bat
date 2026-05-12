@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul

set "ROOT=%~dp0"
set "TOOL=%ROOT%tools\merge_codex_sessions.py"

if not exist "%TOOL%" (
  echo ERROR: merge tool not found:
  echo %TOOL%
  exit /b 2
)

python --version >nul 2>nul
if errorlevel 1 (
  py -3 --version >nul 2>nul
  if errorlevel 1 (
    echo ERROR: Python was not found. Please install Python or add it to PATH.
    exit /b 2
  )
  set "PYTHON_CMD=py -3"
) else (
  set "PYTHON_CMD=python"
)

echo.
echo Syncing Codex local sessions across account/API modes...
echo.
%PYTHON_CMD% "%TOOL%" --apply %*
set "SYNC_EXIT=%ERRORLEVEL%"

if not "%SYNC_EXIT%"=="0" (
  echo.
  echo ERROR: Session sync failed. Codex data was not forcibly changed.
  exit /b %SYNC_EXIT%
)

echo.
echo OK. Restart Codex to refresh the session list.
exit /b 0
