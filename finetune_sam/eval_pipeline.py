#!/usr/bin/env python3
"""Detection, segmentation and tracking metrics of annotator output against the fixed-id labels.

  eval_pipeline.py --from-labels          the SAM tracks the labels were fixed from
  eval_pipeline.py --pred DIR             CVAT XML files with camN in their names

Matching is per camera. People marked 200 (or with no ID) and detections touching
an ignore zone are dropped when they match no labelled person, never counted as
mistakes. There is no AP: the annotator writes no confidence scores.

Mask outlines in the labels are unchanged output of an earlier SAM 3 run, so the
segmentation metrics measure agreement with that run, not with hand-drawn truth.
"""
import argparse, collections, multiprocessing as mp, re
import xml.etree.ElementTree as ET
from pathlib import Path

import cv2
import numpy as np
from scipy.optimize import linear_sum_assignment

from common import (EVERY, TEST_SESSIONS, TRAIN_SESSIONS, decode, load_labels, load_zones)

ALPHAS = np.arange(0.05, 0.96, 0.05)      # HOTA localisation thresholds
BOUNDARY = 0.008                          # boundary tolerance, share of the diagonal (as DAVIS)


def read_predictions(path, camera):
    """{sample: [(track, box, rle)]} from one annotator XML."""
    out = collections.defaultdict(list)
    for track in ET.parse(path).getroot().findall('track'):
        if track.get('label') not in ('person', 'human'):
            continue
        for m in track.findall('mask'):
            f = int(m.get('frame')) * camera['step']      # video frame -> annotation frame
            if m.get('outside') == '1' or f % EVERY or f // EVERY >= camera['n']:
                continue
            box = tuple(int(float(m.get(a))) for a in ('left', 'top', 'width', 'height'))
            out[f // EVERY].append((int(track.get('id')), box, m.get('rle')))
    return out


class Mask:
    """A mask kept as its box crop, clipped to the image."""

    def __init__(self, box, rle, height, width):
        x, y = box[0], box[1]
        part = decode(box, rle)[:max(height - y, 0), :max(width - x, 0)] > 0
        self.x, self.y, self.m = x, y, part
        self.h, self.w = part.shape
        self.area = int(part.sum())

    def inter(self, o):
        x0, y0 = max(self.x, o.x), max(self.y, o.y)
        x1, y1 = min(self.x + self.w, o.x + o.w), min(self.y + self.h, o.y + o.h)
        if x1 <= x0 or y1 <= y0:
            return 0
        return int(np.logical_and(self.m[y0 - self.y:y1 - self.y, x0 - self.x:x1 - self.x],
                                  o.m[y0 - o.y:y1 - o.y, x0 - o.x:x1 - o.x]).sum())

    def iou(self, o):
        both = self.inter(o)
        union = self.area + o.area - both
        return both / union if union else 0.0

    def view(self, image):
        return image[self.y:self.y + self.h, self.x:self.x + self.w]


def boundary_f(a, b, tolerance):
    """F-score of the two outlines, a pixel counting if the other outline is within tolerance."""
    pad = tolerance + 1
    x0, y0 = min(a.x, b.x) - pad, min(a.y, b.y) - pad
    w = max(a.x + a.w, b.x + b.w) + pad - x0
    h = max(a.y + a.h, b.y + b.h) + pad - y0
    edges, near = [], []
    for mask in (a, b):
        canvas = np.zeros((h, w), np.uint8)
        canvas[mask.y - y0:mask.y - y0 + mask.h, mask.x - x0:mask.x - x0 + mask.w] = mask.m
        edge = canvas & (1 - cv2.erode(canvas, np.ones((3, 3), np.uint8)))
        edges.append(edge > 0)
        near.append(cv2.distanceTransform(1 - edge, cv2.DIST_L2, 5) <= tolerance)
    if not edges[0].any() or not edges[1].any():
        return 0.0
    precision = near[0][edges[1]].mean()
    recall = near[1][edges[0]].mean()
    return 2 * precision * recall / (precision + recall) if precision + recall else 0.0


def frames_of(camera, predictions, zone):
    """Per sample: person ids, kept track ids, their IoU matrix, the 0.5 matches and pixel counts."""
    h, w = camera['height'], camera['width']
    tolerance = max(1, int(round(BOUNDARY * np.hypot(h, w))))
    valid = np.ones((h, w), bool) if zone is None else ~zone
    for k in range(camera['n']):
        people = [(c, Mask(l[k][0], l[k][1], h, w)) for c, l in camera['objects'].items() if k in l]
        found = [(t, Mask(box, rle, h, w)) for t, box, rle in predictions.get(k, [])]
        iou = np.array([[t.iou(m) for _, m in found] for _, t in people]).reshape(len(people), len(found))
        matched = {}                                  # person row -> prediction column
        if iou.size:
            for i, j in zip(*linear_sum_assignment(-iou)):
                if iou[i, j] >= 0.5:
                    matched[i] = j
        ignored = [Mask(box, rle, h, w) for box, rle in camera['ignored'].get(k, [])]
        used = set(matched.values())
        keep = [j for j, (_, m) in enumerate(found)
                if j in used or not ((zone is not None and (m.m & m.view(zone)).any())
                                     or any(m.iou(o) > 0.5 for o in ignored))]
        truth_px, pred_px = np.zeros((h, w), bool), np.zeros((h, w), bool)
        for _, m in people:
            m.view(truth_px)[:] |= m.m
        for j in keep:
            found[j][1].view(pred_px)[:] |= found[j][1].m
        pixels = np.array([(truth_px & pred_px & valid).sum(), (truth_px & valid).sum(),
                           (pred_px & valid).sum()], float)
        bf = sum(boundary_f(people[i][1], found[j][1], tolerance) for i, j in matched.items())
        column = {j: n for n, j in enumerate(keep)}
        yield ([c for c, _ in people], [found[j][0] for j in keep], iou[:, keep],
               {i: column[j] for i, j in matched.items()}, pixels, bf)


def count(frames):
    """Additive totals of one camera, so cameras can be summed."""
    frames = list(frames)
    ids = {p: n for n, p in enumerate(sorted({p for f in frames for p in f[0]}))}
    tracks = {t: n for n, t in enumerate(sorted({t for f in frames for t in f[1]}))}
    shape = (len(ids), len(tracks))
    pairs, potential = np.zeros(shape), np.zeros(shape)
    id_frames, track_frames = np.zeros(len(ids)), np.zeros(len(tracks))
    covered = np.zeros(len(ids))
    c = collections.Counter()
    pixels = np.zeros(3)
    last, lost = {}, set()
    for people, found, iou, matched, px, bf in frames:
        g = [ids[p] for p in people]
        t = [tracks[x] for x in found]
        id_frames[g] += 1
        track_frames[t] += 1
        c['truth'] += len(g)
        c['detections'] += len(t)
        c['tp'] += len(matched)
        c['boundary'] += bf
        pixels += px
        for i, j in matched.items():
            person, track = people[i], found[j]
            pairs[g[i], t[j]] += 1
            covered[g[i]] += 1
            c['iou'] += iou[i, j]
            c['dice'] += 2 * iou[i, j] / (1 + iou[i, j])
            c['tp75'] += iou[i, j] >= 0.75
            c['switches'] += person in last and last[person] != track
            c['fragments'] += person in lost
            lost.discard(person)
            last[person] = track
        lost.update(p for i, p in enumerate(people) if i not in matched and p in last)
        if iou.size:
            denominator = iou.sum(0)[None, :] + iou.sum(1)[:, None] - iou
            potential[np.ix_(g, t)] += np.divide(iou, denominator, out=np.zeros_like(iou),
                                                 where=denominator > 0)
    rows, cols = linear_sum_assignment(-pairs)
    c['idtp'] = pairs[rows, cols].sum()
    c['people'] = len(ids)
    share = covered / np.maximum(id_frames, 1)
    c['mostly_tracked'] = int((share >= 0.8).sum())
    c['mostly_lost'] = int((share <= 0.2).sum())

    # HOTA, as in TrackEval: match on overlap weighted by how well the two tracks agree overall
    alignment = potential / np.maximum(id_frames[:, None] + track_frames[None, :] - potential, 1e-9)
    hits = np.zeros((len(ALPHAS),) + shape)
    loc = np.zeros(len(ALPHAS))
    for people, found, iou, *_ in frames:
        if not iou.size:
            continue
        g = [ids[p] for p in people]
        t = [tracks[x] for x in found]
        for i, j in zip(*linear_sum_assignment(-(alignment[np.ix_(g, t)] * iou))):
            over = iou[i, j] >= ALPHAS - 1e-9
            hits[over, g[i], t[j]] += 1
            loc[over] += iou[i, j]
    union = id_frames[None, :, None] + track_frames[None, None, :] - hits
    tp = hits.sum((1, 2))
    return {**c, 'pixels': pixels, 'hota_tp': tp, 'hota_loc': loc,
            'hota_ass': (hits * hits / np.maximum(union, 1)).sum((1, 2))}


def metrics(c):
    truth, det, tp = c['truth'], c['detections'], c['tp']
    fp, fn = det - tp, truth - tp
    both, truth_px, pred_px = c['pixels']
    n = max(tp, 1)
    deta = c['hota_tp'] / np.maximum(truth + det - c['hota_tp'], 1)
    assa = c['hota_ass'] / np.maximum(c['hota_tp'], 1)
    pct = lambda v: f'{v:.1%}'
    return [
        ('DETECTION (mask IoU 0.5)', None),
        ('precision', pct(tp / max(det, 1))),
        ('recall', pct(tp / max(truth, 1))),
        ('F1', pct(2 * tp / max(truth + det, 1))),
        ('recall at IoU 0.75', pct(c['tp75'] / max(truth, 1))),
        ('missed (FN)', f'{int(fn)}'),
        ('false (FP)', f'{int(fp)}'),
        ('SEGMENTATION', None),
        ('mask IoU, matched', pct(c['iou'] / n)),
        ('Dice, matched', pct(c['dice'] / n)),
        ('boundary F, matched', pct(c['boundary'] / n)),
        ('foreground IoU, pixels', pct(both / max(truth_px + pred_px - both, 1))),
        ('foreground Dice, pixels', pct(2 * both / max(truth_px + pred_px, 1))),
        ('PQ', pct(c['iou'] / max(tp + 0.5 * fp + 0.5 * fn, 1))),
        ('TRACKING', None),
        ('HOTA', pct(np.sqrt(deta * assa).mean())),
        ('DetA', pct(deta.mean())),
        ('AssA', pct(assa.mean())),
        ('LocA', pct((c['hota_loc'] / np.maximum(c['hota_tp'], 1)).mean())),
        ('IDF1', pct(2 * c['idtp'] / max(truth + det, 1))),
        ('IDP', pct(c['idtp'] / max(det, 1))),
        ('IDR', pct(c['idtp'] / max(truth, 1))),
        ('ID switches', f"{int(c['switches'])}"),
        ('fragmentations', f"{int(c['fragments'])}"),
        ('MOTA', pct(1 - (fn + fp + c['switches']) / max(truth, 1))),
        ('sMOTSA', pct((c['iou'] - fp - c['switches']) / max(truth, 1))),
        ('people', f"{int(c['people'])}"),
        ('mostly tracked (>=80%)', f"{int(c['mostly_tracked'])}"),
        ('mostly lost (<=20%)', f"{int(c['mostly_lost'])}"),
    ]


def total_of(counts):
    total = {}
    for c in counts:
        for key, value in c.items():
            total[key] = total.get(key, 0) + value
    return total


def evaluate(job):
    camera, path = job
    if path is None:           # the old SAM tracks themselves, on the labelled outlines
        predictions = collections.defaultdict(list)
        for l in camera['objects'].values():
            for k, (box, rle, track) in l.items():
                predictions[k].append((track, box, rle))
        zone = None
    else:
        predictions, zone = read_predictions(path, camera), load_zones(camera)
    return camera['cam'], count(frames_of(camera, predictions, zone))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = ap.add_mutually_exclusive_group(required=True)
    source.add_argument('--from-labels', action='store_true')
    source.add_argument('--pred', type=Path)
    ap.add_argument('--session', default=TEST_SESSIONS[0], choices=TRAIN_SESSIONS + TEST_SESSIONS)
    ap.add_argument('--cam', nargs='+', help='score only these cameras, e.g. cam1')
    args = ap.parse_args()

    jobs = []
    for camera in (c for c in load_labels() if c['session'] == args.session
                   and (not args.cam or c['cam'] in args.cam)):
        path = None
        if args.pred:
            files = [f for f in sorted(args.pred.rglob('*.xml'))
                     if re.search(rf"{camera['cam']}(?!\d)", f.name)]
            if len(files) != 1:
                raise SystemExit(f"expected one XML for {camera['cam']} in {args.pred}, found {len(files)}")
            path = files[0]
        jobs.append((camera, path))
    with mp.Pool(min(len(jobs), 6)) as pool:
        results = pool.map(evaluate, jobs)

    columns = [metrics(c) for _, c in results] + [metrics(total_of(c for _, c in results))]
    print(f"{'':24s}" + ''.join(f'{name:>9s}' for name in [n for n, _ in results] + ['all']))
    for row, (name, value) in enumerate(columns[0]):
        print(name if value is None else
              f'  {name:22s}' + ''.join(f'{column[row][1]:>9s}' for column in columns))


if __name__ == '__main__':
    main()
