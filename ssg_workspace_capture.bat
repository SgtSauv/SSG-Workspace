@echo off
setlocal

set "SCRIPT=%~dp0ssg_workspace.py"

if not exist "%SCRIPT%" exit /b 1

where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw "%SCRIPT%" --capture %*
    exit /b 0
)

where pyw >nul 2>&1
if %errorlevel%==0 (
    start "" pyw -3 "%SCRIPT%" --capture %*
    exit /b 0
)

where py >nul 2>&1
if %errorlevel%==0 (
    start "" /min py -3 "%SCRIPT%" --capture %*
    exit /b 0
)

where python >nul 2>&1
if %errorlevel%==0 (
    start "" /min python "%SCRIPT%" --capture %*
    exit /b 0
)

exit /b 1

