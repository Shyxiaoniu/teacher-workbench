@echo off
title Class Workbench - Server Console
cd /d "%~dp0"
rem Python discovery: bundled runtime first, then system Python.
if exist "..\runtime\win-x64\python\python.exe" (
  "..\runtime\win-x64\python\python.exe" launch.py %*
  goto :done
)
if exist "runtime\win-x64\python\python.exe" (
  "runtime\win-x64\python\python.exe" launch.py %*
  goto :done
)
where py >nul 2>nul
if not errorlevel 1 (
  py -3 launch.py %*
  goto :done
)
where python >nul 2>nul
if not errorlevel 1 (
  python launch.py %*
  goto :done
)
echo [Class Workbench] Python 3.9+ not found.
echo   1. Use the offline package with bundled runtime (recommended);
echo   2. Or install Python with "Add to PATH" checked.
pause
exit /b 1
:done
if errorlevel 1 pause
