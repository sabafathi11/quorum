#!/usr/bin/env python3
"""Can the tracker alone carry a person across a place where their ID broke?

For every break: prompt the tracker with the labelled masks about one second
before SAM lost the track, run it forward, and check the person's mask (IoU >= 0.5)
on the first frame of the new track.
"""
import argparse, collections, json, random, time
from pathlib import Path

import numpy as np
import torch
from PIL import Image

from common import (HERE, LOW, MASK_IN, cameras_for, find_breaks, frame_path, full_mask,
                    load_labels, load_zones, resize_mask, samples_range)

BUCKETS = ['visible (0.2 s)', 'gap up to 2 s', 'gap 2-10 s']
HISTORY = 6        # labelled samples of the old track before the break


def all_breaks(cameras, split):
    return [(camera, b) for camera in cameras_for(cameras, split) for b in sorted(find_breaks(camera, split))]


def load_images(camera, ks, device):
    a = np.stack([np.asarray(Image.open(frame_path(camera, k)).convert('RGB')) for k in ks])
    return (torch.from_numpy(a).to(device).permute(0, 3, 1, 2).float() / 255 - 0.5) / 0.5


@torch.no_grad()
def bridge(model, camera, brk, zone, device='cuda'):
    """IoU of the tracked person on the first frame after the break."""
    from model import rollout
    target, a, b = brk
    labelled = camera['objects'][target]
    lo, _ = samples_range(camera, 'val') if a >= samples_range(camera, 'val')[0] else (0, 0)
    history = sorted(k for k in labelled if lo <= k <= a and labelled[k][2] == labelled[a][2])
    start = history[max(0, len(history) - HISTORY)]
    ks = list(range(start, b + 1))
    people = [target] + [c for c, l in camera['objects'].items() if c != target and start in l][:15]
    h, w = camera['height'], camera['width']
    first = np.stack([resize_mask(full_mask(*camera['objects'][c][start][:2], h, w), MASK_IN) for c in people])
    first = torch.from_numpy((first > 0.5).astype(np.float32))[:, None].to(device)
    with torch.autocast('cuda', dtype=torch.bfloat16):
        out = rollout(model, load_images(camera, ks, device), first)[-1]
    predicted = (out['best'][0].float() > 0) & (out['score'][0, 0].float() > 0)
    truth = torch.from_numpy(resize_mask(full_mask(*labelled[b][:2], h, w), LOW) > 0.5).to(device)
    valid = ~(zone & ~truth)
    union = ((predicted | truth) & valid).sum().item()
    return ((predicted & truth & valid).sum().item() / union) if union else 0.0


def evaluate(model, cameras, split, limit=None, seed=0, log_every=0, device='cuda'):
    breaks = all_breaks(cameras, split)
    if limit and limit < len(breaks):
        breaks = random.Random(seed).sample(breaks, limit)
    zones, rows = {}, []
    for n, (camera, brk) in enumerate(breaks, 1):
        key = (camera['session'], camera['cam'])
        if key not in zones:
            z = load_zones(camera)
            zones[key] = torch.from_numpy(resize_mask(z, LOW) > 0.5 if z is not None
                                          else np.zeros((LOW, LOW), bool)).to(device)
        for attempt in range(30):
            try:
                iou = bridge(model, camera, brk, zones[key], device)
                break
            except torch.cuda.OutOfMemoryError:     # another user took the GPU for a moment
                torch.cuda.empty_cache()
                time.sleep(60)
        else:
            raise RuntimeError('no GPU memory for 30 minutes')
        gap = brk[2] - brk[1]
        rows.append({'session': key[0], 'cam': key[1], 'id': brk[0], 'a': brk[1], 'b': brk[2],
                     'bucket': BUCKETS[0 if gap <= 1 else 1 if gap <= 10 else 2], 'iou': iou})
        if log_every and n % log_every == 0:
            done = sum(r['iou'] >= 0.5 for r in rows)
            print(f'{n}/{len(breaks)} bridged {done / n:.1%}', flush=True)
    return rows


@torch.no_grad()
def ordinary_iou(model, cameras, split, clips=100, device='cuda'):
    """Mean mask IoU on random clips, to see that normal tracking did not get worse."""
    from data import Clips
    from loss import frame_ious
    from model import rollout
    data = Clips(cameras, split, clips, augment=False, seed=3, break_share=0.0)
    ious = []
    for i in range(clips):
        batch = {k: v.to(device) for k, v in data[i].items() if torch.is_tensor(v)}
        with torch.autocast('cuda', dtype=torch.bfloat16):
            outputs = rollout(model, batch['images'], batch['first'])
        ious += frame_ious(outputs, batch['gt'], batch['present'], batch['zone'])
    return float(np.mean(ious))


def summary(rows):
    by = collections.defaultdict(list)
    for r in rows:
        by[r['bucket']].append(r['iou'] >= 0.5)
        by['all up to 10 s'].append(r['iou'] >= 0.5)
    return {k: {'breaks': len(by[k]), 'bridged': float(np.mean(by[k]))}
            for k in BUCKETS + ['all up to 10 s'] if by[k]}


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--split', choices=['val', 'test'], default='val')
    ap.add_argument('--lora', type=Path, help='a checkpoint written by train.py')
    ap.add_argument('--limit', type=int)
    ap.add_argument('--out', type=Path)
    args = ap.parse_args()
    from model import add_lora, load_lora, load_tracker
    model = load_tracker()
    if args.lora:
        saved = torch.load(args.lora, map_location='cpu', weights_only=True)
        layers = add_lora(model, saved['rank'])
        load_lora(layers, saved['lora'])
    cameras = load_labels()
    rows = evaluate(model, cameras, args.split, args.limit, log_every=25)
    result = summary(rows)
    name = args.lora.parent.name if args.lora else 'baseline'
    out = args.out or HERE / 'runs' / f'bridge_{args.split}_{name}.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    ordinary = ordinary_iou(model, cameras, args.split)
    out.write_text(json.dumps({'summary': result, 'ordinary_iou': ordinary, 'rows': rows}))
    print(args.split, name)
    for k, v in result.items():
        print(f"  {k:16s} {v['breaks']:5d} breaks, bridged {v['bridged']:.1%}")
    print(f'  mask IoU on ordinary frames {ordinary:.3f}')
    print('written', out)
