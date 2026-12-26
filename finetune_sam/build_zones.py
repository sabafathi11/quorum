#!/usr/bin/env python3
"""Grow the painted ignore zones until every consistent_id 200 mask touches one.

A zone first grows into pixels where a 200 person was and no staff mask ever was.
The few masks still untouched get a small patch where staff stand least.

Reads  ignore_zones_june_painted.json, the August zones from Beeline-CCTV, and
       the fixed-id labels.
Writes ignore_zones_june.json and ignore_zones_august.json next to this file.
"""
import collections, glob, json, multiprocessing as mp, re
import xml.etree.ElementTree as ET
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
LABELS = '/media/jvn-server/185A27335A270CD61/beefline/annotations/human/fixed-id'
PAINTED = {'June': HERE / 'ignore_zones_june_painted.json',
           'August': Path('/home/jvn-server/saba/Beeline-CCTV/ML/pipeline/config/ignore_zones.json')}
PATCH_RADIUS = 10


def decode(box, rle):
    x, y, w, h = box
    flat = np.zeros(w * h, bool)
    pos = 0
    for i, n in enumerate(int(v) for v in rle.split(',')):
        if i % 2:
            flat[pos:pos + n] = True
        pos += n
    return flat.reshape(h, w)


def encode(mask):
    ys, xs = np.nonzero(mask)
    x, y = int(xs.min()), int(ys.min())
    w, h = int(xs.max()) - x + 1, int(ys.max()) - y + 1
    flat = mask[y:y + h, x:x + w].reshape(-1)
    edges = np.flatnonzero(flat[1:] != flat[:-1]) + 1
    runs = np.diff(np.concatenate(([0], edges, [flat.size]))).tolist()
    if flat[0]:
        runs.insert(0, 0)
    return {'frame': 0, 'box': [x, y, w, h], 'rle': ','.join(map(str, runs))}


def load(path):
    """Per camera file: how often staff cover each pixel, and every 200 mask."""
    session, cam = re.search(r'fixed-id/(\d{8}_\d{6})/(cam\d+)', path).groups()
    period = 'August' if session.startswith('20260811') else 'June'
    root = ET.parse(path).getroot()
    size = root.find('.//meta//original_size')
    staff = np.zeros((int(size.findtext('height')), int(size.findtext('width'))), np.int32)
    outside = []
    for track in root.findall('track'):
        cid = track.get('consistent_id') or ''
        if not cid.isdigit():
            continue
        for m in track.findall('mask'):
            if m.get('outside') == '1':
                continue
            box = tuple(int(float(m.get(k))) for k in ('left', 'top', 'width', 'height'))
            x, y, w, h = box
            if cid == '200':
                outside.append((box, m.get('rle')))
            else:
                staff[y:y + h, x:x + w] += decode(box, m.get('rle'))
    return period, cam, staff, outside


def touches(zone, box, rle):
    x, y, w, h = box
    part = zone[y:y + h, x:x + w]
    return bool(part.any()) and bool(part[decode(box, rle)].any())


def grow(zone, staff, outside):
    seen = np.zeros(zone.shape, bool)
    for (x, y, w, h), rle in outside:
        seen[y:y + h, x:x + w] |= decode((x, y, w, h), rle)
    zone = zone | (seen & (staff == 0))
    patches = 0
    for box, rle in outside:
        if touches(zone, box, rle):
            continue
        x, y, w, h = box
        mask = decode(box, rle)
        counts = np.where(mask, staff[y:y + h, x:x + w], np.iinfo(np.int32).max)
        py, px = np.unravel_index(int(counts.argmin()), counts.shape)
        disk = np.zeros((h, w), np.uint8)
        cv2.circle(disk, (int(px), int(py)), PATCH_RADIUS, 1, -1)
        zone[y:y + h, x:x + w] |= mask & (disk > 0)
        patches += 1
    return zone, patches


if __name__ == '__main__':
    data = {}
    files = sorted(glob.glob(f'{LABELS}/*/cam*_consistent.xml'))
    with mp.Pool(6) as pool:
        for period, cam, staff, outside in pool.imap_unordered(load, files):
            entry = data.setdefault((period, cam), [0, []])
            entry[0] = entry[0] + staff
            entry[1] += outside

    for period, source in PAINTED.items():
        doc = json.loads(source.read_text())
        cams = sorted(set(doc['streams']) | {c for p, c in data if p == period})
        for cam in cams:
            staff, outside = data.get((period, cam), (None, []))
            old = doc['streams'].get(cam, {}).get('keyframes', [])
            assert len(old) <= 1, 'moving zones are not handled'
            if not outside:
                doc['streams'].setdefault(cam, {'width': 1920, 'height': 1080, 'keyframes': []})
                continue
            zone = np.zeros(staff.shape, bool)
            if old:
                x, y, w, h = old[0]['box']
                zone[y:y + h, x:x + w] = decode(old[0]['box'], old[0]['rle'])
            zone, patches = grow(zone, staff, outside)
            doc['streams'][cam] = {'width': zone.shape[1], 'height': zone.shape[0],
                                   'keyframes': [encode(zone)]}
            hit = sum(touches(zone, *m) for m in outside)
            print(f'{period} {cam}: 200 masks touching a zone {hit}/{len(outside)}, '
                  f'patches {patches}, zone area {zone.mean():.1%}', flush=True)
        (HERE / f'ignore_zones_{period.lower()}.json').write_text(json.dumps(doc, indent=1))
