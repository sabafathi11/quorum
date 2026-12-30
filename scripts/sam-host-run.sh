#!/usr/bin/env bash
# Run the unified SAM service from the GPU-ready host environment. This is the
# recovery path for machines where the old private CVAT Docker image is gone.
set -euo pipefail

ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
SAM_PYTHON="${SAM_PYTHON:-$HOME/miniconda3/envs/sam3/bin/python}"
SAM_SOURCE="${SAM_SOURCE:-$HOME/Arian/sam3}"
SAM_CKPT="${SAM_CKPT:-$ROOT/data/models/checkpoints/sam3.1_multiplex_fp16.safetensors}"

for path in "$SAM_PYTHON" "$SAM_SOURCE/sam3/__init__.py" "$SAM_CKPT"; do
  if [ ! -e "$path" ]; then
    printf 'required SAM runtime file is missing: %s\n' "$path" >&2
    exit 2
  fi
done

export PYTHONPATH="$SAM_SOURCE${PYTHONPATH:+:$PYTHONPATH}"
export SAM_CKPT
export SAM_PEOPLE_R8_CKPT="${SAM_PEOPLE_R8_CKPT-$ROOT/finetune_sam/runs/r8/sam3.1_multiplex_people_r8.safetensors}"
export SAM_ANNOTATOR="${SAM_ANNOTATOR:-$ROOT/plugins/sam/annotator}"
export SAM_LISTEN="${SAM_LISTEN:-127.0.0.1}"
export SAM_PORT="${SAM_PORT:-32950}"
export PYTHONUNBUFFERED=1

exec "$SAM_PYTHON" "$ROOT/scripts/model-service-proxy.py" sam
