#!/usr/bin/env python3
"""Merge a trained LoRA into a copy of the runtime checkpoint (same keys, drop-in).

Run the service on the result with SAM_CKPT; the original file is not touched.
"""
import argparse
from pathlib import Path

import torch
from safetensors import safe_open
from safetensors.torch import load_file, save_file

from common import CHECKPOINT


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('lora', type=Path, help='best.pt from a training run')
    ap.add_argument('out', type=Path)
    ap.add_argument('--base', type=Path, default=CHECKPOINT)
    args = ap.parse_args()
    if args.out.exists():
        raise SystemExit(f'{args.out} exists; choose another name')

    saved = torch.load(args.lora, map_location='cpu', weights_only=True)
    state = load_file(str(args.base))
    with safe_open(str(args.base), framework='pt') as f:
        metadata = f.metadata()
    for name, pair in saved['lora'].items():
        key = f'tracker.model.{name}.weight'
        # merged weights stay fp32 so that a small update is not rounded away
        state[key] = state[key].float() + pair['B'].float() @ pair['A'].float()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix('.tmp')
    save_file(state, str(tmp), metadata=metadata)
    tmp.rename(args.out)
    print(f"merged {len(saved['lora'])} layers from step {saved['step']} into {args.out}")


if __name__ == '__main__':
    main()
