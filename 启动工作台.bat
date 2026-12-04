@echo off
title Class Workbench - Server Console
rem Root launcher: forwards to app\start.bat (ASCII-only, no encoding issues).
cd /d "%~dp0app"
if not exist "start.bat" (
  echo [Class Workbench] app\start.bat not found. Package incomplete, please re-download.
  echo.
  pause
  exit /b 1
)
call "start.bat" %*
set "WB_RC=%errorlevel%"
if not "%WB_RC%"=="0" (
  echo.
  echo [Class Workbench] Server exited with code %WB_RC%. Screenshot this window to your teacher.
  echo.
  pause
)
exit /b %WB_RC%
