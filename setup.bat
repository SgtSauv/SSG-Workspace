@echo off
setlocal

set "INSTALLER=%~dp0install_ssg_workspace_shortcut.py"
if not exist "%INSTALLER%" (
    echo [ERROR] install_ssg_workspace_shortcut.py not found in %~dp0
    exit /b 1
)

set "PY_CMD="
where py >nul 2>&1
if %errorlevel%==0 set "PY_CMD=py -3"
if not defined PY_CMD (
    where python >nul 2>&1
    if %errorlevel%==0 set "PY_CMD=python"
)

if not defined PY_CMD (
    echo [ERROR] Python 3 was not found on PATH. Install Python 3.10+ from python.org and re-run setup.bat.
    exit /b 1
)

%PY_CMD% --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Failed to execute Python 3 via "%PY_CMD%".
    exit /b 1
)

%PY_CMD% "%INSTALLER%"
if errorlevel 1 (
    echo [ERROR] Shortcut and Jump List setup failed.
    exit /b 1
)

echo.
echo Right-click the SSG Workspace shortcut and select 'Pin to taskbar'
echo.
exit /b 0
