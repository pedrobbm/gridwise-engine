#!/bin/zsh
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec "$SCRIPT_DIR/.venv/bin/python" -m uvicorn gridwise_engine.api.main:app --reload --port 8000 "$@"
