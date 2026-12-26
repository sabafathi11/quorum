"""Paths, splits, labels and ignore zones shared by every script here."""
import collections, glob, json, pickle, re, sys
import xml.etree.ElementTree as ET
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'third_party' / 'sam_source'))   # the runtime's SAM 3

DATA = Path('/media/jvn-server/185A27335A270CD61/beefline')
LABELS = DATA / 'annotations' / 'human' / 'fixed-id'
CHECKPOINT = HERE.parent / 'data' / 'models' / 'checkpoints' / 'sam3.1_multiplex_fp16.safetensors'
CACHE = HERE / 'cache'

TRAIN_SESSIONS = ['20260604_045509', '20260605_174327', '20260609_010557',
                  '20260612_212745', '20260811_033622']
TEST_SESSIONS = ['20260617_164534']
VAL_FRACTION = 0.2       # last part of every training video, by time

EVERY = 5                # one sample per 5 annotation frames (5 fps)
SECONDS = 0.2            # duration of one sample
IMAGE = 1008             # model input
LOW = 288                # mask logits
MASK_IN = 1152           # mask prompt


def decode(box, rle):
    x, y, w, h = box
    flat = np.zeros(w * h, np.uint8)
    pos = 0
    for i, n in enumerate(int(v) for v in rle.split(',')):
        if i % 2:
            flat[pos:pos + n] = 1
        pos += n
    return flat.reshape(h, w)


def full_mask(box, rle, height, width):
    x, y, w, h = box
    out = np.zeros((height, width), np.uint8)
    part = out[y:y + h, x:x + w]
    part[:] = decode(box, rle)[:part.shape[0], :part.shape[1]]
    return out


def resize_mask(mask, size):
    """Area-averaged resize to a square; returns a float map in 0..1."""
    return cv2.resize(mask.astype(np.float32), (size, size), interpolation=cv2.INTER_AREA)


def split_of(session):
    return 'test' if session in TEST_SESSIONS else 'train'


def video_path(session, cam):
    return DATA / 'videos' / session / f'{cam}_{session}.mp4'


def parse_camera(xml):
    """One camera's labels on the 5 fps sample grid.

    objects[id][k] = (box, rle, sam_track) for staff; ignored[k] = [(box, rle)]
    for people marked 200 or without an ID. k = annotation_frame // EVERY.
    """
    session, cam = re.search(r'(\d{8}_\d{6})/(cam\d+)_', str(xml)).groups()
    root = ET.parse(xml).getroot()
    size = int(root.find('.//meta//size').text)
    width = int(root.find('.//meta//original_size/width').text)
    height = int(root.find('.//meta//original_size/height').text)
    cap = cv2.VideoCapture(str(video_path(session, cam)))
    frames = cap.get(cv2.CAP_PROP_FRAME_COUNT)
    cap.release()
    step = round(size / frames)          # some videos keep every 5th annotated frame
    assert step >= 1 and EVERY % step == 0, (session, cam, step)
    objects, ignored = collections.defaultdict(dict), collections.defaultdict(list)
    for track in root.findall('track'):
        if track.get('label') not in ('person', 'human'):
            continue
        cid = track.get('consistent_id') or ''
        for m in track.findall('mask'):
            f = int(m.get('frame'))
            if m.get('outside') == '1' or f % EVERY or f // step >= frames:
                continue
            box = tuple(int(float(m.get(a))) for a in ('left', 'top', 'width', 'height'))
            if cid.isdigit() and cid != '200':
                objects[int(cid)][f // EVERY] = (box, m.get('rle'), int(track.get('id')))
            else:
                ignored[f // EVERY].append((box, m.get('rle')))
    n = int(min((size + EVERY - 1) // EVERY, (frames - 1) * step // EVERY + 1))
    return {'session': session, 'cam': cam, 'width': width, 'height': height,
            'step': step, 'n': n, 'objects': dict(objects), 'ignored': dict(ignored)}


def load_labels():
    path = CACHE / 'labels.pkl'
    if not path.exists():
        import multiprocessing as mp
        files = [f for s in TRAIN_SESSIONS + TEST_SESSIONS
                 for f in sorted(glob.glob(f'{LABELS}/{s}/cam*_{s}_consistent.xml'))]
        with mp.Pool(6) as pool:
            cameras = pool.map(parse_camera, files)
        CACHE.mkdir(exist_ok=True)
        path.write_bytes(pickle.dumps(cameras))
    return pickle.loads(path.read_bytes())


def frame_path(camera, k):
    return CACHE / 'frames' / camera['session'] / camera['cam'] / f'{k:06d}.jpg'


def load_zones(camera):
    """Full-resolution boolean ignore zone of one camera, or None."""
    period = 'august' if camera['session'].startswith('20260811') else 'june'
    doc = json.loads((HERE / f'ignore_zones_{period}.json').read_text())
    keyframes = doc['streams'].get(camera['cam'], {}).get('keyframes', [])
    if not keyframes:
        return None
    k = keyframes[0]
    return full_mask(tuple(k['box']), k['rle'], camera['height'], camera['width']) > 0


def samples_range(camera, split):
    """The sample indices a split may use in one camera."""
    cut = int(camera['n'] * (1 - VAL_FRACTION))
    return {'train': (0, cut), 'val': (cut, camera['n']), 'test': (0, camera['n'])}[split]


def cameras_for(cameras, split):
    want = 'test' if split == 'test' else 'train'
    return [c for c in cameras if split_of(c['session']) == want]


def find_breaks(camera, split, max_gap=50):
    """Places where one person's ID carries on in a different SAM track."""
    lo, hi = samples_range(camera, split)
    out = []
    for cid, labelled in camera['objects'].items():
        ks = sorted(k for k in labelled if lo <= k < hi)
        for a, b in zip(ks, ks[1:]):
            if labelled[a][2] != labelled[b][2] and b - a <= max_gap:
                out.append((cid, a, b))
    return out
