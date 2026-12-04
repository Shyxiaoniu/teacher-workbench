@echo off
chcp 65001 >nul
rem 根目录启动器：真正程序在 app 文件夹，这里只做转发（2026-12-04）
cd /d "%~dp0app"
if not exist "启动教师端.bat" (
  echo [启动工作台] 没找到 app\启动教师端.bat，压缩包可能不完整，请重新下载。
  pause
  exit /b 1
)
call "启动教师端.bat" %*
