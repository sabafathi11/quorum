#!/usr/bin/env python3
"""One page of results from whatever has finished so far."""
import json

from common import HERE

runs = HERE / 'runs'
for split in ('val', 'test'):
    files = {name: runs / f'bridge_{split}_{name}.json' for name in ('baseline', 'r8')}
    results = {name: json.loads(p.read_text()) for name, p in files.items() if p.exists()}
    if not results:
        continue
    print(f'\n{split}: share of ID breaks the tracker carries across')
    print(f"  {'':18s}{'breaks':>7s}" + ''.join(f'{n:>10s}' for n in results))
    first = next(iter(results.values()))['summary']
    for bucket, v in first.items():
        print(f"  {bucket:18s}{v['breaks']:7d}"
              + ''.join(f"{r['summary'][bucket]['bridged']:10.1%}" for r in results.values()))
    print(f"  {'IoU ordinary':25s}" + ''.join(f"{r['ordinary_iou']:10.3f}" for r in results.values()))

log = runs / 'r8' / 'log.jsonl'
if log.exists():
    scored = [r for r in map(json.loads, log.read_text().splitlines()) if 'val_loss' in r]
    print('\ntraining (validation subset)')
    for r in scored:
        print(f"  step {r['step']:5d}  bridged {r.get('bridged', 0):6.1%}  loss {r['val_loss']:.4f}  IoU {r['val_iou']:.3f}")
best = runs / 'r8' / 'best.pt'
if best.exists():
    import torch
    print('best weights are from step', torch.load(best, map_location='cpu', weights_only=True)['step'],
          '(step 0 means training did not help)')
