#!/usr/bin/env python3
"""Parse the labels and extract every 5 fps frame once, resized to the model input."""
import multiprocessing as mp

import cv2
from PIL import Image

from common import IMAGE, EVERY, frame_path, load_labels, video_path


def extract(camera):
    step = EVERY // camera['step']           # video frames per sample
    first = frame_path(camera, 0)
    first.parent.mkdir(parents=True, exist_ok=True)
    todo = {k * step: k for k in range(camera['n']) if not frame_path(camera, k).exists()}
    cap = cv2.VideoCapture(str(video_path(camera['session'], camera['cam'])))
    written = 0
    for f in range(max(todo, default=-1) + 1):     # sequential: seeking is not frame exact
        if not cap.grab():
            break
        if f in todo:
            ok, img = cap.retrieve()
            if not ok:
                continue
            # Same resize and colour order as sam3's own video loader.
            out = Image.fromarray(img[:, :, ::-1]).resize((IMAGE, IMAGE))
            tmp = frame_path(camera, todo[f]).with_suffix('.tmp')
            out.save(tmp, 'JPEG', quality=92)
            tmp.rename(frame_path(camera, todo[f]))
            written += 1
    cap.release()
    missing = sum(not frame_path(camera, k).exists() for k in range(camera['n']))
    print(f"{camera['session']} {camera['cam']}: wrote {written}, missing {missing} of {camera['n']}", flush=True)
    return missing


if __name__ == '__main__':
    cameras = load_labels()
    with mp.Pool(6) as pool:
        missing = sum(pool.map(extract, cameras, chunksize=1))
    print(f'done: {len(cameras)} cameras, {missing} frames missing')
