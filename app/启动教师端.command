#!/bin/bash
cd "$(dirname "$0")" || exit 1
xattr -dr com.apple.quarantine . 2>/dev/null
# 随包 runtime 优先（离线无 Python 也能跑）；架构不匹配再退回系统 python3
ARCH=$(uname -m)
if [ "$ARCH" = "arm64" ] && [ -x "../runtime/mac-arm64/python/bin/python3" ]; then
  PY="../runtime/mac-arm64/python/bin/python3"
elif [ "$ARCH" = "x86_64" ] && [ -x "../runtime/mac-x64/python/bin/python3" ]; then
  PY="../runtime/mac-x64/python/bin/python3"
elif command -v python3 >/dev/null 2>&1; then PY=python3
else PY=python; fi
"$PY" launch.py "$@"
