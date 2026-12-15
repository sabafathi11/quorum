#!/usr/bin/env bash
# Run the tested Stage 2 1B demo in its isolated environment.
set -euo pipefail
ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
MODEL_DIR="${INTERNVIDEO_MODEL_DIR:-$ROOT/data/models/internvideo2}"
INTERNVIDEO_PYTHON="${INTERNVIDEO_PYTHON:-$MODEL_DIR/env/bin/python}"
INTERNVIDEO_SOURCE="${INTERNVIDEO_SOURCE:-$MODEL_DIR/source}"
export INTERNVIDEO_CHECKPOINT="${INTERNVIDEO_CHECKPOINT:-$MODEL_DIR/weights/internvideo2_1b_stage2.pth}"
export INTERNVIDEO_CONFIG="${INTERNVIDEO_CONFIG:-$INTERNVIDEO_SOURCE/demo/internvideo2_stage2_config.py}"
export INTERNVIDEO_TOKENIZER="${INTERNVIDEO_TOKENIZER:-$MODEL_DIR/weights/bert-tokenizer}"
for path in "$INTERNVIDEO_PYTHON" "$INTERNVIDEO_SOURCE/demo/utils.py" "$INTERNVIDEO_CHECKPOINT" "$INTERNVIDEO_CONFIG" "$INTERNVIDEO_TOKENIZER/vocab.txt"; do
  if [ ! -e "$path" ]; then
    printf 'required InternVideo runtime file is missing: %s\nSee plugins/actions/README.md\n' "$path" >&2
    exit 2
  fi
done
export PYTHONPATH="$INTERNVIDEO_SOURCE${PYTHONPATH:+:$PYTHONPATH}"
export INTERNVIDEO2_SKIP_BERT_PRETRAIN=1
export INTERNVIDEO_LISTEN="${INTERNVIDEO_LISTEN:-127.0.0.1}"
export INTERNVIDEO_PORT="${INTERNVIDEO_PORT:-32951}"
export PYTHONUNBUFFERED=1
exec "$INTERNVIDEO_PYTHON" "$ROOT/scripts/model-service-proxy.py" internvideo
