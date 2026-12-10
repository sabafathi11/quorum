#!/usr/bin/env bash
# Start the Quorum server. Everything else is a plugin.
set -euo pipefail
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || { echo "no .venv/bin/python — see README.md (Setup)" >&2; exit 1; }
if ! .venv/bin/python -c 'import fastapi, uvicorn, numpy, PIL' 2>/dev/null; then
  echo "Quorum dependencies are missing. Install them with: .venv/bin/pip install -e ." >&2
  exit 1
fi
if ! command -v ffprobe >/dev/null 2>&1; then
  echo "Warning: ffprobe is not on PATH; capture building and video preparation need it." >&2
fi
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "Warning: ffmpeg is not on PATH; video preparation, SAM and action recognition need it." >&2
fi
exec .venv/bin/python -m quorum serve "$@"
