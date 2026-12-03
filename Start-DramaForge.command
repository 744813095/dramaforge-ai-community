#!/bin/sh
cd "$(dirname "$0")" || exit 1
for interpreter in python3.12 python3; do
    if command -v "$interpreter" >/dev/null 2>&1 && "$interpreter" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))'; then
        exec "$interpreter" start_dramaforge.py "$@"
    fi
done
echo "请先安装 Python 3.12（https://www.python.org/downloads/）和 Node.js 22 或更新版（https://nodejs.org/）。"
exit 1
