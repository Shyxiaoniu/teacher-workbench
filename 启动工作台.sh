#!/bin/bash
# 根目录启动器（Linux 用）：真正程序在 app 文件夹，这里只做转发（2026-12-04）
cd "$(dirname "$0")/app" || exit 1
if [ ! -f "启动教师端.sh" ]; then
  echo "[启动工作台] 没找到 app/启动教师端.sh，压缩包可能不完整，请重新下载。"
  exit 1
fi
exec "./启动教师端.sh" "$@"
