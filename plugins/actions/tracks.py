"""Effective tracks, source-frame intervals and exact crop sampling."""
import base64
import hashlib
import io
import json
import math
import sys
import importlib.util
from pathlib import Path

import numpy as np

from quorum import probe

spec = importlib.util.spec_from_file_location("quorum_action_frames", Path(__file__).resolve().parents[1] / "sam" / "frames.py")
frames = importlib.util.module_from_spec(spec)
spec.loader.exec_module(frames)


def effective(host, cid):
    p = host.plugins.get("masks")
    if p:
        return sys.modules[p.module_name].effective_objects(host, cid)
    return [dict(r) for r in host.db.all(
        "SELECT o.id object_id,o.layer_id,o.key,o.label,s.key stream FROM objects o "
        "JOIN layers l ON l.id=o.layer_id JOIN streams s ON s.id=o.stream_id "
        "WHERE l.capture_id=? AND l.type='mask.rle'", cid)]


def resolve(host, cid, stream, key):
    rows = [r for r in effective(host, cid) if r["stream"] == stream and r["key"] == str(key)]
    if len(rows) != 1:
        raise ValueError(f"track {stream}:{key} is missing or ambiguous; select a current track")
    o = dict(host.db.one("SELECT * FROM objects WHERE id=?", rows[0]["object_id"]))
    st = dict(host.db.one("SELECT * FROM streams WHERE id=? AND capture_id=?", o["stream_id"], cid))
    shapes = [dict(r) for r in host.db.all("SELECT frame,outside,payload FROM shapes WHERE object_id=? ORDER BY frame", o["id"])]
    for s in shapes:
        s["payload"] = json.loads(s["payload"])
    return o, st, shapes


def active(shapes, frame):
    # All callers walk short clips; no interpolation is invented between masks.
    prior = next((s for s in reversed(shapes) if s["frame"] <= frame), None)
    return prior["payload"].get("box") if prior and not prior["outside"] else None


def visible_spans(o, st, shapes):
    out = []
    end = min(o["last_frame"] + 1, st["n_frames"])
    for i, s in enumerate(shapes):
        stop = min(shapes[i + 1]["frame"] if i + 1 < len(shapes) else end, end)
        if not s["outside"] and s["payload"].get("box") and s["frame"] < stop:
            if out and out[-1][1] == s["frame"]:
                out[-1][1] = stop
            else:
                out.append([s["frame"], stop])
    return out


def annotation_spans(host, cid, o, st, shapes):
    """Exclude ignored foregrounds using the same predicate as mask review."""
    plugin = host.plugins.get("ignore_zones")
    if not plugin:
        return visible_spans(o, st, shapes)
    mod = sys.modules[plugin.module_name]
    zones = mod.state_for(host, cid)["zones"]
    zone_keys = (zones.get(st["key"]) or {}).keys()
    if not zone_keys:
        return visible_spans(o, st, shapes)
    cuts = sorted({s["frame"] for s in shapes} | {int(f) for f in zone_keys})
    filtered = []
    shape_index = 0
    prior = None
    for f in cuts:
        while shape_index < len(shapes) and shapes[shape_index]["frame"] <= f:
            prior = shapes[shape_index]
            shape_index += 1
        if prior is None:
            continue
        ignored = mod.contains(mod.zone_from_state(zones, st["key"], f), prior["payload"])
        filtered.append({"frame": f, "outside": int(prior["outside"] or ignored), "payload": prior["payload"]})
    return visible_spans(o, st, filtered)


def validate_interval(o, st, shapes, start, end):
    if start < 0 or end <= start or end > st["n_frames"]:
        raise ValueError("interval must satisfy 0 ≤ start_frame < end_frame ≤ stream frame count (end exclusive)")
    if not any(a <= start and end <= b for a, b in visible_spans(o, st, shapes)):
        raise ValueError("interval must stay inside a continuous visible part of this track")


def times(st):
    stamps = probe.unpack(st["timestamps"])
    if stamps is None or len(stamps) != st["n_frames"] or not len(stamps):
        raise ValueError("stream needs source presentation timestamps; re-probe it on the Data panel")
    return stamps


def boundary(stamps, frame):
    if frame < len(stamps):
        return int(stamps[frame]) / 1e6
    diffs = np.diff(stamps)
    positive = diffs[diffs > 0]
    return (int(stamps[-1]) + (int(np.median(positive)) if len(positive) else 40000)) / 1e6


def end_time(stamps, frame):
    """Do not extend the last observed picture across a recorder outage."""
    end = boundary(stamps, frame)
    last = boundary(stamps, frame - 1)
    if end - last > 1:
        positive = np.diff(stamps)
        positive = positive[(positive > 0) & (positive <= 1000000)]
        return last + (float(np.median(positive)) / 1e6 if len(positive) else .04)
    return end


def fingerprint(st, shapes, start, end):
    # A crop or clock change invalidates a pending prediction, even if the key survived.
    relevant = [{"frame": start, "box": active(shapes, start)}] + [s for s in shapes if start < s["frame"] < end]
    value = [json.loads(st["media"] or "{}").get("path"), st["width"], st["height"], relevant,
             hashlib.sha256(bytes(st["timestamps"] or b"")).hexdigest(), start, end]
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def sample(st, shapes, start, end, scale, check):
    from PIL import Image
    stamps = times(st)
    lo, hi = boundary(stamps, start), end_time(stamps, end)
    targets = lo + (np.arange(4) + .5) / 4 * (hi - lo)
    indices = np.clip(np.searchsorted(stamps, targets * 1e6, side="right") - 1, start, end - 1).astype(int).tolist()
    media = json.loads(st["media"] or "{}")
    path = Path(media.get("path") or "")
    if not path.is_file():
        raise ValueError("source video is missing")
    jpegs = frames.many(path, stamps, indices, check=check)
    images, boxes = [], []
    for f, jpeg in zip(indices, jpegs):
        check()
        box = active(shapes, f)
        if not box or len(box) != 4:
            raise ValueError(f"track has no box at source frame {f}")
        x, y, w, h = map(float, box)
        if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 0 or h <= 0:
            raise ValueError("track has an invalid bounding box")
        if x < 0 or y < 0 or x + w > st["width"] or y + h > st["height"]:
            raise ValueError("track box lies outside the source image")
        side = max(2, round(max(w, h) * scale))
        left, top = round(x + w / 2 - side / 2), round(y + h / 2 - side / 2)
        with Image.open(io.BytesIO(jpeg)) as image:
            if image.size != (st["width"], st["height"]):
                raise ValueError("source dimensions differ from track coordinates; re-probe this video")
            crop = image.convert("RGB").crop((left, top, left + side, top + side)).resize((224, 224))
            buf = io.BytesIO(); crop.save(buf, format="JPEG", quality=92)
        images.append(base64.b64encode(buf.getvalue()).decode())
        boxes.append(box)
    return images, {"frames": indices, "timestamps_seconds": [int(stamps[f]) / 1e6 for f in indices],
                    "boxes_xywh": boxes, "crop_scale": scale, "interval_seconds": [lo, hi]}
