#!/bin/zsh
# Usage: ./run_monitor.sh watch_devices.py
#        ./run_monitor.sh watch_server.py
#        ./run_monitor.sh watch_engine.py
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec "$SCRIPT_DIR/.venv/bin/python" "$SCRIPT_DIR/$1"
