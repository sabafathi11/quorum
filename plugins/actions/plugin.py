"""Track-linked action intervals and reviewable InternVideo2 predictions."""
from __future__ import annotations

import importlib.util
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path

import numpy as np
from fastapi import Body, Depends, HTTPException, Request

from quorum.api.deps import current_user
from quorum.sdk import Conflict, Plugin, Tool

HERE = Path(__file__).resolve().parent


def load(name):
    key = f"quorum_plugins.actions.{name}"
    spec = importlib.util.spec_from_file_location(key, HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


schema, tracks, client = load("schema"), load("tracks"), load("client")
PLUGIN = Plugin(id="actions", name="Action recognition", web="actions.js",
                description="Annotate track intervals and review InternVideo2 action suggestions.")
PLUGIN.tool(Tool(id="actions", title="Actions", icon="▶", order=27,
                 description="Label track intervals, run InternVideo2 and export action datasets."))


def capture(host, cid):
    row = host.db.one("SELECT * FROM captures WHERE id=?", cid)
    if row is None:
        raise ValueError(f"no capture {cid}")
    return dict(row)


def settings(host, cid):
    from quorum.model_backend import replicate_url

    value, version = host.ctx("actions").doc_get(cid, "settings", {})
    s = host.plugins["actions"].settings
    return {"url": replicate_url("internvideo") or (value or {}).get("url") or os.environ.get("INTERNVIDEO_URL") or s.get("url", ""),
            "prompts": (value or {}).get("prompts") or schema.PROMPTS, "version": version}


def endpoint(host, cid):
    s = host.plugins["actions"].settings
    return client.InternVideo(settings(host, cid)["url"], os.environ.get("INTERNVIDEO_TOKEN", ""),
                             float(s.get("timeout", 180)))


def action_ops(host, cid):
    # Read the namespace directly: unrelated mask edits must not exhaust a 5000-op page.
    rows = host.db.all("SELECT * FROM ops WHERE capture_id=? AND undone=0 AND kind LIKE 'actions.%' ORDER BY id", cid)
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]


def fold(ops):
    out = {}
    for op in ops:
        if op.get("undone"):
            continue
        p = op["payload"]
        if op["kind"] == "actions.set":
            out[p["id"]] = {**p, "actor": op["actor"], "op_id": op["id"]}
        elif op["kind"] == "actions.delete":
            out.pop(p["id"], None)
    return list(out.values())


def valid(host, cid, body, check_fingerprint=False):
    capture(host, cid)
    if not isinstance(body, dict):
        raise ValueError("action must be an object")
    start = schema.integer(body.get("start_frame"), "start_frame")
    end = schema.integer(body.get("end_frame"), "end_frame")
    stream, key = body.get("stream"), body.get("track")
    if not isinstance(stream, str) or not isinstance(key, str):
        raise ValueError("stream and track must be strings")
    o, st, shapes = tracks.resolve(host, cid, stream, key)
    tracks.validate_interval(o, st, shapes, start, end)
    if not any(a <= start and end <= b for a, b in tracks.annotation_spans(host, cid, o, st, shapes)):
        raise ValueError("interval crosses an ignore zone; choose an interval in the annotation area")
    stamps = tracks.times(st)
    if np.any(np.diff(stamps[start:end]) > 1000000):
        raise ValueError("interval crosses a recorder outage longer than one second; split it at the gap")
    if tracks.end_time(stamps, end) <= tracks.boundary(stamps, start):
        raise ValueError("interval must have positive presentation duration")
    label = body.get("label")
    if not isinstance(label, str) or not label or len(label) > 80 or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in label):
        raise ValueError("label must use lowercase letters, numbers and underscores (max 80)")
    if label not in settings(host, cid)["prompts"]:
        raise ValueError("label is not in this capture's action vocabulary; configure its prompts first")
    evidence = body.get("evidence") or {}
    if not isinstance(evidence, dict):
        raise ValueError("evidence must be an object")
    if check_fingerprint and evidence.get("track_fingerprint") and evidence["track_fingerprint"] != tracks.fingerprint(st, shapes, start, end):
        raise ValueError("the track or source changed after inference; run recognition again")
    note = body.get("note", "")
    if not isinstance(note, str) or len(note) > 4000:
        raise ValueError("note must be text of at most 4000 characters")
    aid = body.get("id") or uuid.uuid4().hex
    if not isinstance(aid, str) or not aid or len(aid) > 100:
        raise ValueError("invalid action ID")
    return {"id": aid, "stream": stream, "track": key, "label": label,
            "start_frame": start, "end_frame": end, "note": note, "evidence": evidence}


@PLUGIN.validator("set")
def validate_proposal(host, cid, payload):
    try:
        if not isinstance(payload.get("id"), str) or not payload["id"]:
            return "action op needs an interval ID"
        valid(host, cid, payload, True)
    except (ValueError, TypeError, KeyError) as e:
        return str(e)


@PLUGIN.validator("delete")
def validate_delete(host, cid, payload):
    if not isinstance(payload.get("id"), str) or not payload["id"]:
        return "delete needs an action interval ID"


def state_for(host, cid):
    capture(host, cid)
    out = []
    for a in fold(action_ops(host, cid)):
        reason = validate_proposal(host, cid, a)
        out.append({**a, "stale_reason": reason})
    return out


def http(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (ValueError, KeyError, TypeError) as e:
        raise HTTPException(400, str(e)) from None


@PLUGIN.route.get("/{cid}/state")
def state(cid: int, request: Request, user=Depends(current_user)):
    return {"annotations": http(state_for, request.app.state.host, cid),
            "settings": settings(request.app.state.host, cid), "score_note": schema.SCORE_NOTE}


@PLUGIN.route.put("/{cid}/settings")
def put_settings(cid: int, request: Request, body: dict = Body(...), user=Depends(current_user)):
    host = request.app.state.host
    http(capture, host, cid)
    url = str(body.get("url", "")).strip()
    if url:
        http(client.InternVideo, url)
    vocab = http(schema.prompts, body.get("prompts"))
    version = http(schema.integer, body.get("version"), "version")
    try:
        host.ctx("actions", user["name"]).doc_put(cid, "settings", {"url": url, "prompts": vocab}, version)
    except Conflict as e:
        raise HTTPException(409, str(e)) from None
    host.publish(cid, {"t": "actions", "capture_id": cid})
    return settings(host, cid)


@PLUGIN.route.get("/{cid}/status")
def status(cid: int, request: Request, user=Depends(current_user)):
    host = request.app.state.host
    http(capture, host, cid)
    try:
        result = endpoint(host, cid).call("/health", timeout=4)
        ok = result.get("ready") is True and result.get("model") == schema.MODEL
        return {"ok": ok, "url": settings(host, cid)["url"], "service": result,
                "why": "" if ok else result.get("error") or "InternVideo model is loading or incompatible"}
    except ValueError as e:
        return {"ok": False, "url": settings(host, cid)["url"], "why": str(e)}


@PLUGIN.route.post("/{cid}/annotations")
def save(cid: int, request: Request, body: dict = Body(...), user=Depends(current_user)):
    host = request.app.state.host
    payload = http(valid, host, cid, body, bool(body.get("evidence")))
    op = host.append_op(cid, "actions.set", payload, user["name"])
    return {"op": op}


@PLUGIN.route.delete("/{cid}/annotations/{aid}")
def delete(cid: int, aid: str, request: Request, user=Depends(current_user)):
    host = request.app.state.host
    if not any(a["id"] == aid for a in http(state_for, host, cid)):
        raise HTTPException(404, "no action interval with that ID")
    return {"op": host.append_op(cid, "actions.delete", {"id": aid}, user["name"])}


def recognize(ctx, body):
    cid = ctx.capture_id
    start = schema.integer(body.get("start_frame"), "start_frame")
    end = schema.integer(body.get("end_frame"), "end_frame")
    o, st, shapes = tracks.resolve(ctx.host, cid, str(body.get("stream", "")), str(body.get("track", "")))
    tracks.validate_interval(o, st, shapes, start, end)
    if not any(a <= start and end <= b for a, b in tracks.annotation_spans(ctx.host, cid, o, st, shapes)):
        raise ValueError("interval crosses an ignore zone; choose an interval in the annotation area")
    stamps = tracks.times(st)
    if np.any(np.diff(stamps[start:end]) > 1000000):
        raise ValueError("interval crosses a recorder outage; split it at the gap")
    if tracks.end_time(stamps, end) - tracks.boundary(stamps, start) > 120:
        raise ValueError("recognize at most 120 seconds at once; use auto-annotate for longer ranges")
    path = Path(json.loads(st["media"] or "{}").get("path") or "")
    if not ctx.cfg.is_media_allowed(path):
        raise ValueError("source video is outside configured media_roots")
    vocab = schema.prompts(body.get("prompts") or settings(ctx.host, cid)["prompts"])
    scale = schema.number(body.get("crop_scale", 1.1), "crop_scale", 1, 3)
    ctx.check()
    images, evidence = tracks.sample(st, shapes, start, end, scale, ctx.check)
    ctx.progress(.5, f"Recognizing {st['key']}:{o['key']}") if ctx.params.get("_single") else ctx.check()
    answer = schema.prediction(endpoint(ctx.host, cid).call(
        "/predict", {"images": images, "prompts": vocab}, model_work=ctx.model_work), vocab)
    ctx.check()
    evidence.update({**answer, "prompts": vocab,
                     "track_fingerprint": tracks.fingerprint(st, shapes, start, end)})
    best, second = answer["ranking"][:2]
    margin = answer["scores"][best] - answer["scores"][second]
    result = {"stream": st["key"], "track": o["key"], "start_frame": start, "end_frame": end,
              "label": best, "evidence": evidence, "margin": margin, "object_id": o["id"]}
    if ctx.params.get("_single"):
        result["preview_images"] = images
    return result


@PLUGIN.job("recognize", title="Recognize this track interval")
def recognize_job(ctx):
    ctx.params["_single"] = True
    result = recognize(ctx, ctx.params)
    return {"prediction": result, "message": f"Suggested {result['label']}; review before saving"}


def windows(st, spans, seconds, stride, gap):
    stamps = tracks.times(st)
    # Recorder holes also end a clip; repeated timestamps retain their source indices.
    for lo, hi in spans:
        cuts = [lo] + [i for i in range(lo + 1, hi) if (int(stamps[i]) - int(stamps[i - 1])) / 1e6 > gap] + [hi]
        for a, b in zip(cuts, cuts[1:]):
            t, stop = tracks.boundary(stamps, a), tracks.boundary(stamps, b - 1)
            while t <= stop:
                start = max(a, int(np.searchsorted(stamps, t * 1e6, side="left")))
                end = min(b, int(np.searchsorted(stamps, (t + seconds) * 1e6, side="left")))
                if end > start:
                    yield start, end
                t += stride


@PLUGIN.job("auto", title="Auto-annotate actions", params={
    "window_seconds": {"type": "number", "default": 5, "label": "Window (seconds)"},
    "stride_seconds": {"type": "number", "default": 5, "label": "Stride (seconds)"},
    "crop_scale": {"type": "number", "default": 1.1, "label": "Worker crop context scale"},
    "min_cosine": {"type": "number", "default": 0.2, "label": "Minimum cosine similarity"},
    "min_margin": {"type": "number", "default": 0.02, "label": "Minimum top-label margin"},
}, description="Scan existing tracks, producing suggestions for human review. Does not create tracks.")
def auto_job(ctx):
    cid = ctx.capture_id
    capture(ctx.host, cid)
    if "proposals" not in ctx.host.plugins:
        raise ValueError("enable the proposals plugin to review automatic action suggestions")
    p = ctx.params
    duration = schema.number(p.get("window_seconds", 5), "window_seconds", .25, 120)
    stride = schema.number(p.get("stride_seconds", duration), "stride_seconds", .25, 120)
    gap = schema.number(p.get("max_gap_seconds", 1), "max_gap_seconds", .01, 1)
    minimum = schema.number(p.get("min_cosine", .2), "min_cosine", -1, 1)
    margin = schema.number(p.get("min_margin", .02), "min_margin", 0, 2)
    vocab = schema.prompts(p.get("prompts") or settings(ctx.host, cid)["prompts"])
    targets = tracks.effective(ctx.host, cid)
    selected = p.get("tracks")
    if selected is not None:
        if not isinstance(selected, list) or not selected or any(not isinstance(t, dict) for t in selected):
            raise ValueError("tracks must be a nonempty list of {stream, track}")
        targets = [r for r in targets if any(t.get("stream") == r["stream"] and str(t.get("track")) == r["key"] for t in selected)]
    else:
        targets = [r for r in targets if r["label"] == p.get("track_label", "person")]
    if not targets:
        raise ValueError("no tracks to annotate; create or import person tracks first")
    work = []
    for r in targets:
        ctx.check()
        o, st, shapes = tracks.resolve(ctx.host, cid, r["stream"], r["key"])
        spans = tracks.annotation_spans(ctx.host, cid, o, st, shapes)
        if selected is not None and "start_frame" in p:
            lo, hi = schema.integer(p["start_frame"], "start_frame"), schema.integer(p.get("end_frame"), "end_frame")
            if lo < 0 or hi <= lo or hi > st["n_frames"]:
                raise ValueError("invalid scan interval")
            spans = [[max(a, lo), min(b, hi)] for a, b in spans if max(a, lo) < min(b, hi)]
        for start, end in windows(st, spans, duration, stride, gap):
            work.append({"stream": r["stream"], "track": r["key"], "start_frame": start, "end_frame": end})
            if len(work) > 100000:
                raise ValueError("scan exceeds 100000 windows; select fewer tracks")
    proposal_mod = sys.modules[ctx.host.plugins["proposals"].module_name]
    added, skipped = 0, 0
    pending = []

    def flush():
        nonlocal added
        if not pending:
            return
        # Another reviewer or scan may update the queue while inference runs.
        for attempt in range(4):
            try:
                added += proposal_mod.add(ctx.host, cid, "actions.internvideo2", pending)
                pending.clear()
                return
            except Conflict:
                if attempt == 3:
                    raise

    try:
        for i, target in enumerate(work):
            ctx.progress(i / max(1, len(work)), f"Action window {i + 1}/{len(work)}")
            result = recognize(ctx, {**p, **target, "prompts": vocab})
            if result["label"] == "other" or result["evidence"]["scores"][result["label"]] < minimum or result["margin"] < margin:
                skipped += 1
                continue
            payload = {k: result[k] for k in ("stream", "track", "start_frame", "end_frame", "label", "evidence")}
            identity = [target, result["label"], result["evidence"]["track_fingerprint"], vocab, p.get("crop_scale", 1.1)]
            pid = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
            payload["id"] = pid
            # Preserve a human's existing overlapping interval, including a different label.
            if any(a["stream"] == payload["stream"] and a["track"] == payload["track"] and
                   a["start_frame"] < payload["end_frame"] and payload["start_frame"] < a["end_frame"]
                   for a in fold(action_ops(ctx.host, cid))):
                skipped += 1
                continue
            st = ctx.db.one("SELECT frame_map FROM streams WHERE capture_id=? AND key=?", cid, result["stream"])
            fm = np.frombuffer(st["frame_map"], dtype="<i4") if st["frame_map"] else None
            frame = int(np.searchsorted(fm, target["start_frame"])) if fm is not None else target["start_frame"]
            pending.append({
                "id": pid, "kind": "actions.set", "payload": payload,
                "title": f"{result['stream']}:{result['track']} · {result['label']} · frames {target['start_frame']}–{target['end_frame']}",
                "confidence": max(0, min(1, result["margin"])),
                "note": "Queue priority is the cosine margin, not a probability. " + schema.SCORE_NOTE,
                "support": {"cosine": result["evidence"]["scores"][result["label"]], "margin": result["margin"],
                            "sample_frames": result["evidence"]["frames"]},
                "focus": {"frame": frame, "objects": [result["object_id"]]}})
            if len(pending) >= 16:
                flush()
    finally:
        # Cancellation retains suggestions from windows already completed.
        flush()
    return {"proposals": added, "skipped": skipped, "windows": len(work),
            "message": f"{added} action suggestions ready for review; {skipped} windows skipped"}


exports = load("exports")


@PLUGIN.exporter("dataset", title="Action dataset (AVA / ActivityNet / CVAT)", params={
    "format": {"type": "string", "default": "all", "label": "Format: all, ava, activitynet, cvat"},
    "subset": {"type": "string", "default": "training", "label": "Split: training, validation, testing"},
})
def export_dataset(ctx):
    return exports.export(ctx, state_for(ctx.host, ctx.capture_id), tracks, schema,
                          settings(ctx.host, ctx.capture_id)["prompts"])
