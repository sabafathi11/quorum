"""Training and validation clips."""
import random

import cv2
import numpy as np
import torch
from PIL import Image

from common import (IMAGE, LOW, MASK_IN, cameras_for, find_breaks, frame_path, full_mask,
                    load_zones, resize_mask, samples_range)

CLIP = 8
MAX_OBJECTS = 8


class Clips(torch.utils.data.Dataset):
    """Item i is deterministic for a given seed, so validation is repeatable."""

    def __init__(self, cameras, split, length, augment, seed=0, break_share=0.7):
        self.cameras = cameras_for(cameras, split)
        self.split, self.length, self.augment = split, length, augment
        self.seed, self.break_share = seed, break_share
        self.breaks = [(i, b) for i, c in enumerate(self.cameras) for b in find_breaks(c, split)]
        self.sizes = [samples_range(c, split)[1] - samples_range(c, split)[0] for c in self.cameras]
        self._zones = {}

    def __len__(self):
        return self.length

    def zone(self, index):
        if index not in self._zones:
            z = load_zones(self.cameras[index])
            self._zones[index] = None if z is None else resize_mask(z, LOW)
        return self._zones[index]

    def plan(self, rng):
        """Pick a camera, the sample indices of the clip and the people to follow."""
        for _ in range(100):
            if self.breaks and rng.random() < self.break_share:
                index, (target, a, b) = rng.choice(self.breaks)
                ks = self.around_break(rng, self.cameras[index], target, a, b)
            else:
                index = rng.choices(range(len(self.cameras)), self.sizes)[0]
                lo, hi = samples_range(self.cameras[index], self.split)
                stride = rng.randint(1, 5)
                start = rng.randrange(lo, max(lo + 1, hi - stride * (CLIP - 1)))
                ks = [k for k in range(start, start + stride * CLIP, stride) if k < hi]
                target = None
            objects = self.cameras[index]['objects']
            people = [c for c, labelled in objects.items() if ks[0] in labelled]
            # at least one later frame must have a label to learn from
            if len(ks) >= 2 and people and any(k in objects[c] for c in people for k in ks[1:]):
                rng.shuffle(people)
                if target in people:
                    people.remove(target)
                    people.insert(0, target)
                return index, ks, people[:MAX_OBJECTS]
        raise RuntimeError('could not sample a clip')

    def around_break(self, rng, camera, target, a, b):
        """Frames up to the break, a couple inside the gap, then frames where SAM lost the ID."""
        lo, hi = samples_range(camera, self.split)
        before = sorted(k for k in camera['objects'][target] if lo <= k <= a)
        stride = rng.randint(1, 3)
        pre = [before[max(len(before) - 1 - i * stride, 0)] for i in (2, 1, 0)]
        gap = sorted(rng.sample(range(a + 1, b), min(2, b - a - 1)))
        stride = rng.randint(1, 3)
        post = [b + i * stride for i in range(CLIP - len(pre) - len(gap))]
        return sorted({k for k in pre + gap + post if k < hi})

    def __getitem__(self, i):
        for attempt in range(5):      # a bad clip must not stop a long run
            try:
                return self.build(i + attempt * 1_000_003)
            except Exception as error:
                print(f'clip {i} failed, taking another: {error!r}', flush=True)
                last = error
        raise last

    def build(self, i):
        rng = random.Random(self.seed * 1_000_003 + i)
        index, ks, people = self.plan(rng)
        camera = self.cameras[index]
        h, w = camera['height'], camera['width']
        images = np.stack([np.asarray(Image.open(frame_path(camera, k)).convert('RGB')) for k in ks])
        gt = np.zeros((len(ks), len(people), LOW, LOW), np.float32)
        present = np.zeros((len(ks), len(people)), bool)
        first = np.zeros((len(people), MASK_IN, MASK_IN), np.float32)
        for t, k in enumerate(ks):
            for j, c in enumerate(people):
                label = camera['objects'][c].get(k)
                if label is None:
                    continue          # unknown, not "absent": ignored by the loss
                mask = full_mask(label[0], label[1], h, w)
                gt[t, j] = resize_mask(mask, LOW)
                present[t, j] = True
                if t == 0:
                    first[j] = resize_mask(mask, MASK_IN)
        z = self.zone(index)
        zone = np.zeros((LOW, LOW), np.float32) if z is None else z
        zone = np.broadcast_to(zone, (len(ks), LOW, LOW)).copy()

        if self.augment:
            moved = augment(rng, images, gt, first, zone)
            # a crop can push a prompted person out of the picture
            keep = [j for j in range(len(people)) if (moved[2][j] > 0.5).any()]
            if keep:
                images, gt, first, zone = moved
                gt, first, present = gt[:, keep], first[keep], present[:, keep]
                people = [people[j] for j in keep]
                present = present & (gt > 0.5).any((2, 3))
        images = torch.from_numpy(images.copy()).permute(0, 3, 1, 2).float() / 255
        return {'images': (images - 0.5) / 0.5,
                'first': torch.from_numpy((first > 0.5).astype(np.float32))[:, None],
                'gt': torch.from_numpy(gt > 0.5), 'present': torch.from_numpy(present),
                'zone': torch.from_numpy(zone > 0.5),
                'meta': (camera['session'], camera['cam'], ks, people)}


def augment(rng, images, gt, first, zone):
    """The same flip, scale, shift and colour change for every frame of a clip."""
    if rng.random() < 0.5:
        images, gt = images[:, :, ::-1], gt[..., ::-1]
        first, zone = first[..., ::-1], zone[..., ::-1]
    scale = rng.uniform(0.85, 1.2)
    dx, dy = rng.uniform(-0.1, 0.1), rng.uniform(-0.1, 0.1)

    def warp(a, size):
        c = size / 2
        m = np.float32([[scale, 0, c * (1 - scale) + dx * size], [0, scale, c * (1 - scale) + dy * size]])
        return cv2.warpAffine(np.ascontiguousarray(a), m, (size, size), flags=cv2.INTER_LINEAR)

    images = np.stack([warp(x, IMAGE) for x in images])
    gt = np.stack([np.stack([warp(m, LOW) for m in frame]) for frame in gt])
    first = np.stack([warp(m, MASK_IN) for m in first])
    zone = np.stack([warp(z, LOW) for z in zone])
    gain, contrast = rng.uniform(0.8, 1.2), rng.uniform(0.8, 1.2)
    images = np.clip((images.astype(np.float32) - 128) * contrast + 128 * gain, 0, 255).astype(np.uint8)
    return images, gt, first, zone


def one(batch):
    return batch[0]
