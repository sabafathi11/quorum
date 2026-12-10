"""Action dataset projections. Only reviewed intervals enter these files."""
import csv
import json
import math
import re
import xml.etree.ElementTree as ET


def export(ctx, annotations, tracks, schema, vocabulary):
    fmt = ctx.params.get("format", "all")
    subset = ctx.params.get("subset", "training")
    if fmt not in ("all", "ava", "activitynet", "cvat"):
        raise ValueError("format must be all, ava, activitynet or cvat")
    if subset not in ("training", "validation", "testing"):
        raise ValueError("subset must be training, validation or testing")
    cap = dict(ctx.db.one("SELECT * FROM captures WHERE id=?", ctx.capture_id))
    # Untrusted capture/stream keys never become paths.
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", cap["key"])[:80]
    out = ctx.cfg.data_dir / "exports" / f"{safe}_actions_{ctx.job_id}"
    out.mkdir(parents=True, exist_ok=False)
    accepted = [a for a in annotations if not a.get("stale_reason")]
    labels = sorted(vocabulary)
    label_ids = {label: i + 1 for i, label in enumerate(labels)}
    rows, database, videos = [], {}, {}
    files = []
    streams = ctx.db.all("SELECT * FROM streams WHERE capture_id=? ORDER BY idx", ctx.capture_id)
    for index, strow in enumerate(streams):
        ctx.check()
        st = dict(strow)
        actions = [a for a in accepted if a["stream"] == st["key"]]
        if not actions:
            continue
        stamps = tracks.times(st)
        origin = int(stamps[0]) / 1e6
        video_id = f"capture_{ctx.capture_id}_stream_{st['id']}"
        duration = tracks.boundary(stamps, len(stamps)) - origin
        videos[video_id] = {"stream": st["key"], "media": json.loads(st["media"] or "{}"),
                            "width": st["width"], "height": st["height"], "timestamp_origin_seconds": origin}
        database[video_id] = {"duration": duration, "subset": subset, "annotations": []}
        root = ET.Element("annotations")
        ET.SubElement(root, "version").text = "1.1"
        task = ET.SubElement(ET.SubElement(root, "meta"), "task")
        for key, val in {"name": video_id, "size": st["n_frames"], "mode": "interpolation",
                         "start_frame": 0, "stop_frame": st["n_frames"] - 1}.items():
            ET.SubElement(task, key).text = str(val)
        original = ET.SubElement(task, "original_size")
        ET.SubElement(original, "width").text = str(st["width"])
        ET.SubElement(original, "height").text = str(st["height"])
        xml_labels = ET.SubElement(task, "labels")
        for label in labels:
            node = ET.SubElement(xml_labels, "label")
            ET.SubElement(node, "name").text = label
            ET.SubElement(node, "type").text = "any"
            attrs = ET.SubElement(node, "attributes")
            for name in ("track_id", "interval_id", "note"):
                attr = ET.SubElement(attrs, "attribute")
                for tag, text in {"name": name, "mutable": "False", "input_type": "text", "default_value": "", "values": ""}.items():
                    ET.SubElement(attr, tag).text = text
        persons = {key: i + 1 for i, key in enumerate(sorted({a["track"] for a in actions}))}
        for n, a in enumerate(actions):
            ctx.check()
            o, _, shapes = tracks.resolve(ctx.host, ctx.capture_id, st["key"], a["track"])
            start, end = a["start_frame"], a["end_frame"]
            begin, stop = tracks.boundary(stamps, start) - origin, tracks.end_time(stamps, end) - origin
            database[video_id]["annotations"].append({"label": a["label"], "segment": [begin, stop],
                                                       "track_id": a["track"], "interval_id": a["id"]})
            if fmt in ("all", "ava"):
                # AVA labels people on integer-second frames. Do not round short
                # intervals into a second that was never annotated.
                for second in range(math.ceil(begin - 1e-9), math.ceil(stop - 1e-9)):
                    frame = int(stamps.searchsorted((second + origin) * 1e6, side="right")) - 1
                    if not start <= frame < end:
                        continue
                    box = tracks.active(shapes, frame)
                    if box is None:
                        continue
                    x, y, w, h = box
                    xyxy = [max(0, min(1, v)) for v in (x / st["width"], y / st["height"],
                              (x + w) / st["width"], (y + h) / st["height"])]
                    rows.append([video_id, second, *[f"{v:.6f}" for v in xyxy], label_ids[a["label"]], persons[a["track"]]])
            if fmt in ("all", "cvat"):
                track = ET.SubElement(root, "track", id=str(n), label=a["label"], source="manual")
                # Emit every source frame: CVAT linearly interpolates sparse boxes,
                # while Quorum holds each mask until its next keyframe.
                for f in range(start, min(end + 1, st["n_frames"])):
                    if f % 1000 == 0:
                        ctx.check()
                    x, y, w, h = tracks.active(shapes, min(f, end - 1))
                    node = ET.SubElement(track, "box", frame=str(f), outside=str(int(f == end)),
                        keyframe="1", occluded="0", xtl=str(x), ytl=str(y), xbr=str(x + w), ybr=str(y + h), z_order="0")
                    for name, value in {"track_id": a["track"], "interval_id": a["id"], "note": a.get("note", "")}.items():
                        ET.SubElement(node, "attribute", name=name).text = value
        if fmt in ("all", "cvat"):
            p = out / f"{video_id}.xml"
            ET.ElementTree(root).write(p, encoding="utf-8", xml_declaration=True)
            files.append(str(p))
        ctx.progress((index + 1) / max(1, len(streams)), f"Exported {st['key']}")
    if fmt in ("all", "ava"):
        p = out / "ava.csv"
        with p.open("w", newline="") as f:
            csv.writer(f).writerows(sorted(set(tuple(r) for r in rows)))
        files.append(str(p))
        p = out / "action_list.pbtxt"
        p.write_text("\n".join(f'item {{\n  name: "{label}"\n  id: {i}\n}}' for label, i in label_ids.items()))
        files.append(str(p))
    if fmt in ("all", "activitynet"):
        p = out / "activitynet.json"
        p.write_text(json.dumps({"version": "1.3", "taxonomy": [], "database": database}, indent=2))
        files.append(str(p))
    manifest = {"format": "quorum.actions/v1", "subset": subset,
        "capture": {"id": ctx.capture_id, "key": cap["key"]},
        "labels": label_ids, "videos": videos, "annotations": accepted,
        "excluded_stale": [a for a in annotations if a.get("stale_reason")],
        "semantics": {"frames": "zero-based source frames; [start_frame, end_frame)",
            "time": "seconds relative to the first source presentation timestamp",
            "ava": "headerless video_id,timestamp,x1,y1,x2,y2,action_id,person_id; normalized boxes; custom label map",
            "activitynet": "temporal projection with track_id and interval_id extensions; boxes in CVAT XML",
            "cvat": "one action-labeled track per interval; original actor key in track_id attribute",
            "coverage": "unannotated time is unknown; short intervals without an integer second have no AVA row"}}
    p = out / "manifest.json"; p.write_text(json.dumps(manifest, indent=2)); files.append(str(p))
    return {"files": files, "dir": str(out), "download_path": out.name,
            "message": f"Exported {len(accepted)} reviewed intervals; excluded {len(annotations) - len(accepted)} stale intervals"}
