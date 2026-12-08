"""Extract the original camera frames used by SAM.

The capture timeline maps to stream frame numbers. A stream frame is identified
by its presentation timestamp and its position among frames with that timestamp.
Select the complete group from FFmpeg, verify its size, then use that position
to pick the correct picture. A timestamp alone cannot identify a duplicate.
"""
from __future__ import annotations

import re
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np

from quorum import probe

class NoFrame(RuntimeError):
    pass


# ------------------------------------------------------------------- lookup
def times_of(stamps: np.ndarray | None, frames) -> list[float]:
    """Stream frame numbers -> seconds. Out-of-range is an error, not a clamp:
    a clamped frame is a wrong picture that looks like a right one."""
    if stamps is None or not len(stamps):
        raise NoFrame(
            "this stream has no frame timestamps, so a frame number cannot be turned "
            "into a picture — re-probe it on the capture's Data panel")
    out = []
    for f in frames:
        f = int(f)
        if f < 0 or f >= len(stamps):
            raise NoFrame(f"frame {f} is outside this stream's {len(stamps)} frames")
        out.append(int(stamps[f]) / 1e6)
    return out


def stamps_for(db, stream_id: int) -> np.ndarray | None:
    r = db.one("SELECT timestamps FROM streams WHERE id=?", int(stream_id))
    return probe.unpack(r["timestamps"]) if r else None


# --------------------------------------------------------------- extraction
def one(path: str | Path, stamps: np.ndarray | None, frame: int,
        roi=None, quality: int = 2) -> bytes:
    return many(path, stamps, [frame], roi, quality)[0]


def many(path: str | Path, stamps: np.ndarray | None, frames, roi=None,
         quality: int = 2, check=None) -> list[bytes]:
    """Decode once and return the requested stream frames in caller order."""
    wanted = [int(f) for f in frames]
    if not wanted:
        return []
    times_of(stamps, wanted)  # Validate frame indices before indexing.
    targets = [int(stamps[f]) for f in wanted]
    distinct = sorted(set(targets))
    lo, hi = distinct[0] / 1e6, distinct[-1] / 1e6

    # Seek before the first group so its earlier members are available, even
    # when only the last member is wanted. Keep absolute source timestamps.
    seek = ["-seek_timestamp", "1", "-ss", f"{lo - 2:.6f}"] if lo > 2 else []
    # Match the stored microsecond timestamps. A tolerance can accidentally
    # select the adjacent frame if its timestamp is close but distinct.
    select = "+".join(f"eq(pts,{stamp})" for stamp in distinct)
    vf = f"trim=end={hi + 0.5:.6f},settb=AVTB,select='{select}',showinfo=checksum=0"
    if crop := _crop(roi):
        vf += f",{crop}"

    with tempfile.TemporaryDirectory() as work:
        out = Path(work)
        log = _ffmpeg(["-nostdin", "-nostats", "-v", "info", "-y", "-copyts",
                       *seek, "-i", str(path), "-map", "0:v:0", "-vf", vf,
                       "-fps_mode", "passthrough", "-q:v", str(quality),
                       "-f", "image2", str(out / "f%05d.jpg")],
                      timeout=180 if len(wanted) == 1 else 1800, check=check)
        files = sorted(out.glob("f*.jpg"), key=lambda f: int(f.stem[1:]))
        decoded = [int(pts) for pts in re.findall(
            r"\[Parsed_showinfo_[^\]]+\]\s+n:\s*\d+\s+pts:\s*(-?\d+)\b", log)]
        if len(decoded) != len(files):
            raise NoFrame(f"could not match FFmpeg's frames to timestamps in {Path(path).name}")

        groups = {}
        for stamp, jpeg in zip(decoded, files):
            groups.setdefault(stamp, []).append(jpeg)

        starts = {}
        for stamp in distinct:
            start = int(stamps.searchsorted(stamp, side="left"))
            end = int(stamps.searchsorted(stamp, side="right"))
            count = len(groups.get(stamp, []))
            if count != end - start:
                raise NoFrame(f"{Path(path).name} has {count} decoded frames at "
                              f"{stamp / 1e6:.6f}s, expected {end - start}; "
                              "cannot match them to the stream's frame numbers")
            starts[stamp] = start
        return [groups[stamp][f - starts[stamp]].read_bytes()
                for f, stamp in zip(wanted, targets)]


def _crop(roi) -> str:
    if not roi:
        return ""
    x, y, w, h = (int(v) for v in roi)
    return f"crop={w}:{h}:{x}:{y}"


def _ffmpeg(args: list[str], timeout: int, check=None) -> str:
    exe = probe._need("ffmpeg")
    deadline = time.monotonic() + timeout
    # FFmpeg can log a line for every frame. A file keeps it from blocking
    # on a full pipe while we wait or check whether the job was cancelled.
    with tempfile.TemporaryFile() as log:
        p = subprocess.Popen([exe, *args], stdout=subprocess.DEVNULL, stderr=log)
        try:
            while p.poll() is None:
                if check:
                    check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise NoFrame(f"ffmpeg did not finish within {timeout}s")
                try:
                    p.wait(timeout=min(remaining, 0.4) if check else remaining)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        log.seek(0)
        output = log.read().decode(errors="replace")
        if p.returncode != 0:
            lines = output.strip().splitlines()
            raise NoFrame(f"ffmpeg failed: {lines[-1] if lines else p.returncode}")
        return output


# --------------------------------------------------------------------- roi
def roi_for(points, box, width: int, height: int, pad: float = 1.6,
            min_side: int = 224, max_fraction: float = 0.45):
    """A crop that makes a small object big enough for SAM to see.

    SAM rescales whatever it is given to a fixed square, so a person 130 px
    wide in a 1920×1080 frame arrives about 70 px tall, while the same person
    inside a 400 px crop arrives nearly full size. That is the entire reason
    this exists, and it is why the ROI is computed from the *prompt*, not from
    the frame.

    Returns `[x, y, w, h]`, or None when the prompt already covers enough of
    the frame that cropping would only lose context. Even sides, because
    yuv420p wants them.
    """
    xs, ys = [], []
    for p in points or ():
        xs.append(float(p[0])); ys.append(float(p[1]))
    if box:
        xs += [float(box[0]), float(box[2])]
        ys += [float(box[1]), float(box[3])]
    if not xs:
        return None
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    w = max((x1 - x0) * (1 + pad), min_side)
    h = max((y1 - y0) * (1 + pad), min_side)
    side = max(w, h)                                   # square: SAM squashes anyway
    if side * side >= max_fraction * width * height:
        return None
    x = int(round(cx - side / 2)); y = int(round(cy - side / 2))
    w = h = int(round(side))
    x = max(0, min(x, width - 1)); y = max(0, min(y, height - 1))
    w = min(w, width - x); h = min(h, height - y)
    w -= w % 2; h -= h % 2
    return [x, y, w, h] if w >= 32 and h >= 32 else None
