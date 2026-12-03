#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
if [ ! -d ".venv" ]; then
  python3 -m venv .venv
fi
source .venv/bin/activate
python -c "import fastapi, faster_whisper, zeroconf" 2>/dev/null || pip install -r requirements.txt
xdg-open http://localhost:8000 >/dev/null 2>&1 || true
python app.py
