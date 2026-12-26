#!/usr/bin/env python3
"""LoRA finetune of the tracker's memory attention.

One update = --accum clips. Every --val-every updates the run is scored on fixed
validation clips (loss, mask IoU) and fixed validation breaks (bridging rate).
Writes runs/<name>/{log.jsonl, last.pt, best.pt}; --resume continues from last.pt.
"""
import argparse, json, math, random, time
from pathlib import Path

import cv2
import torch

from bridge_eval import evaluate, summary
from common import HERE, cameras_for, frame_path, load_labels
from data import Clips, one
from loss import clip_loss, frame_ious
from model import add_lora, load_lora, load_tracker, lora_state, rollout


def arguments():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--name', required=True)
    ap.add_argument('--steps', type=int, default=1500, help='optimizer updates')
    ap.add_argument('--accum', type=int, default=4, help='clips per update')
    ap.add_argument('--lr', type=float, default=1e-4)
    ap.add_argument('--rank', type=int, default=8)
    ap.add_argument('--warmup', type=int, default=50)
    ap.add_argument('--val-every', type=int, default=250)
    ap.add_argument('--val-clips', type=int, default=60)
    ap.add_argument('--val-breaks', type=int, default=150, help='0 skips the bridging test')
    ap.add_argument('--patience', type=int, default=3, help='validations without a better bridging rate')
    ap.add_argument('--overfit', type=int, default=0, metavar='N', help='train and validate on N fixed clips')
    ap.add_argument('--workers', type=int, default=4)
    ap.add_argument('--seed', type=int, default=0)
    ap.add_argument('--resume', action='store_true')
    return ap.parse_args()


def check_frames(cameras):
    short = [f"{c['session']}/{c['cam']}" for c in cameras_for(cameras, 'train')
             if not all(frame_path(c, k).exists() for k in range(c['n']))]
    if short:
        raise SystemExit(f'frames missing for {len(short)} cameras (run prepare.py): {short[:5]}')


def to_gpu(item):
    return {k: (v.cuda(non_blocking=True) if torch.is_tensor(v) else v) for k, v in item.items()}


def forward(model, batch, random_slots):
    with torch.autocast('cuda', dtype=torch.bfloat16):
        outputs = rollout(model, batch['images'], batch['first'], random_slots=random_slots)
    return outputs, clip_loss(outputs, batch['gt'], batch['present'], batch['zone'])


@torch.no_grad()
def validate(model, items, cameras, val_breaks):
    total, ious = 0.0, []
    for item in items:
        batch = to_gpu(item)
        outputs, (loss, _) = forward(model, batch, random_slots=False)
        total += loss.item()
        ious += frame_ious(outputs, batch['gt'], batch['present'], batch['zone'])
    result = {'val_loss': total / len(items), 'val_iou': sum(ious) / max(len(ious), 1)}
    if val_breaks:
        bridged = summary(evaluate(model, cameras, 'val', limit=val_breaks))
        result['bridged'] = bridged['all up to 10 s']['bridged']
        result['by_gap'] = {k: round(v['bridged'], 3) for k, v in bridged.items()}
    return result


def main():
    args = arguments()
    torch.manual_seed(args.seed)
    random.seed(args.seed)
    run = HERE / 'runs' / args.name
    if (run / 'last.pt').exists() and not args.resume:
        raise SystemExit(f'{run} already has a run; pass --resume or another --name')
    run.mkdir(parents=True, exist_ok=True)

    cameras = load_labels()
    check_frames(cameras)
    model = load_tracker()
    layers = add_lora(model, args.rank)
    params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(params, lr=args.lr, weight_decay=0.01)

    def lr_at(step):
        warmup = min(1.0, (step + 1) / max(args.warmup, 1))
        return warmup * (0.1 + 0.45 * (1 + math.cos(math.pi * min(step / args.steps, 1.0))))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lr_at)
    start, best, stale = 0, None, 0
    if args.resume:
        saved = torch.load(run / 'last.pt', map_location='cpu', weights_only=True)
        assert saved['rank'] == args.rank, 'resume with the same --rank'
        load_lora(layers, saved['lora'])
        optimizer.load_state_dict(saved['optimizer'])
        scheduler.load_state_dict(saved['scheduler'])
        start, best, stale = saved['step'], saved['best'], saved['stale']

    if args.overfit:
        fixed = Clips(cameras, 'train', args.overfit, augment=False, seed=args.seed)
        val_items = [fixed[i] for i in range(args.overfit)]
        args.val_breaks = 0
        train_items = (val_items[i % args.overfit] for i in range(start * args.accum, args.steps * args.accum))
    else:
        val_set = Clips(cameras, 'val', args.val_clips, augment=False, seed=1)
        val_items = [val_set[i] for i in range(args.val_clips)]
        clips = Clips(cameras, 'train', args.steps * args.accum, augment=True, seed=args.seed + 2)
        train_items = iter(torch.utils.data.DataLoader(
            clips, batch_size=1, collate_fn=one, sampler=range(start * args.accum, len(clips)),
            num_workers=args.workers, pin_memory=True, worker_init_fn=lambda _: cv2.setNumThreads(0)))

    log = (run / 'log.jsonl').open('a')

    def write(record):
        log.write(json.dumps(record) + '\n')
        log.flush()
        print(json.dumps(record), flush=True)

    def save(path, step, **extra):
        tmp = path.with_suffix('.tmp')
        torch.save({'step': step, 'rank': args.rank, 'lora': lora_state(layers), **extra}, tmp)
        tmp.rename(path)

    def score(result):
        """Higher is better: bridging rate first, validation loss as the tie break."""
        return [result.get('bridged', 0.0), -result['val_loss']]

    if not args.resume:
        result = validate(model, val_items, cameras, args.val_breaks)
        write({'step': 0, **result})            # the untouched model
        best = score(result)
        save(run / 'best.pt', 0, metrics=result)

    seen, running, skipped, errors, clock = 0, 0.0, 0, 0, time.time()
    for step in range(start + 1, args.steps + 1):
        optimizer.zero_grad(set_to_none=True)
        for _ in range(args.accum):
            item = next(train_items)
            try:
                _, (loss, _) = forward(model, to_gpu(item), random_slots=not args.overfit)
                if not loss.requires_grad or not torch.isfinite(loss):
                    skipped += 1
                    continue
                (loss / args.accum).backward()
                running += loss.item()
                seen += 1
            except torch.cuda.OutOfMemoryError:     # another user took the GPU for a moment
                skipped += 1
                loss = None
                torch.cuda.empty_cache()
                time.sleep(30)
            except Exception as error:              # one odd clip; many would be a real fault
                skipped += 1
                errors += 1
                print(f'skipped a clip: {error!r}', flush=True)
                if errors > 50:
                    raise
        if any(p.grad is not None for p in params):
            torch.nn.utils.clip_grad_norm_(params, 1.0)
            optimizer.step()
        scheduler.step()

        if step % 10 == 0 or step == args.steps:
            write({'step': step, 'loss': running / max(seen, 1), 'lr': scheduler.get_last_lr()[0],
                   'skipped': skipped, 'sec_per_step': (time.time() - clock) / (step - start) if step > start else None,
                   'peak_gb': torch.cuda.max_memory_allocated() / 1e9})
            seen, running = 0, 0.0
        if step % args.val_every == 0 or step == args.steps:
            result = validate(model, val_items, cameras, args.val_breaks)
            write({'step': step, **result})
            stale = 0 if score(result)[0] > best[0] else stale + 1     # a higher bridging rate
            if score(result) > best:
                best = score(result)
                save(run / 'best.pt', step, metrics=result)
        if step % 25 == 0 or step % args.val_every == 0 or step == args.steps:
            save(run / 'last.pt', step, optimizer=optimizer.state_dict(), scheduler=scheduler.state_dict(),
                 best=best, stale=stale)
        if args.val_breaks and stale >= args.patience:
            print(f'bridging rate has not improved for {stale} validations; stopping at step {step}')
            break
    print('finished; best', best, 'saved in', run / 'best.pt')


if __name__ == '__main__':
    main()
