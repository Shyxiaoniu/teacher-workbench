#!/bin/bash
cd "$(dirname "$0")" || exit 1
# 随包 runtime 优先（离线无 Python 也能跑）；架构不匹配再退回系统 python3
ARCH=$(uname -m)
if [ "$ARCH" = "x86_64" ] && [ -x "../runtime/linux-x64/bin/python3" ]; then
  PY="../runtime/linux-x64/bin/python3"
elif [ "$ARCH" = "aarch64" ] && [ -x "../runtime/linux-arm64/bin/python3" ]; then
  PY="../runtime/linux-arm64/bin/python3"
elif command -v python3 >/dev/null 2>&1; then PY=python3
else PY=python; fi
"$PY" launch.py "$@"
