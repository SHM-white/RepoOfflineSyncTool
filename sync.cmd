@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion

set "sync_shell=pwsh.exe"
pwsh.exe -NoLogo -NoProfile -NonInteractive -Command "exit 0" >nul 2>&1
if errorlevel 1 set "sync_shell=powershell.exe"

%sync_shell% -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync.ps1" %*
set "sync_exit=%ERRORLEVEL%"
if "%sync_exit%"=="0" exit /b 0
if "%~1"=="" (
    echo Repo Offline Sync exited with code %sync_exit%.
    pause
)
exit /b %sync_exit%
