"""identity — the cross-stream claim that two tracks are the same thing.

This is the only entity in the system that spans streams, and it is a plugin
because most multi-view work never needs it. Three ops, folded into one map:

    identity.link    {items}        these belong together (smallest existing id wins, else a new one)
    identity.assign  {items, cid}   put these on exactly this id
    identity.clear   {items}        back to unassigned

`items` is a list of [stream key, object key]. The fold is order-dependent only
where it has to be (allocating a fresh id), which is why the op log is the
source of truth and the map below is a cache of it.
"""
from __future__ import annotations

import json
import sys
from bisect import bisect_left, bisect_right
from collections import Counter, OrderedDict, defaultdict
from heapq import heappop, heappush, merge
from itertools import chain, groupby
from threading import Lock
from weakref import WeakKeyDictionary

import numpy as np
from pathlib import Path

from fastapi import Depends, Request

from quorum.api.deps import current_user
from quorum.filters import ObjectFilter
from quorum.sdk import Plugin, Tool

PLUGIN = Plugin(
    id="identity",
    name="Identity",
    description="Stitch tracks across streams into one identity per person.",
    web="identity.js",
)

PLUGIN.tool(Tool(id="identity", title="Identity", icon="◈", order=10,
                 needs_layer_types=["mask.rle"],
                 description="Give the same id to tracks that are the same thing in different cameras."))

OUTSIDE = 200          # the sentinel the sync-id UI uses for 'person is outside'


# --------------------------------------------------------------------- fold
def fold(ops) -> dict:
    """Replay the operation history into assignments."""
    a: dict[str, dict[str, int]] = {}
    used: set[int] = set()
    for op in ops:
        _apply_op(op, a, used)
    return {s: m for s, m in a.items() if m}


def _apply_op(op, a, used):
    def cur(stream, key):
        return a.get(stream, {}).get(key)

    kind = op["kind"]
    p = op.get("payload") or {}
    items = [(str(s), str(k)) for s, k in (p.get("items") or [])]
    if kind == "identity.clear":
        for s, k in items:
            a.get(s, {}).pop(k, None)
    elif kind == "identity.assign":
        cid = int(p.get("cid"))
        if cid != OUTSIDE:
            used.add(cid)
        for s, k in items:
            a.setdefault(s, {})[k] = cid
    elif kind == "identity.link":
        now = [cur(s, k) for s, k in items]
        have = sorted({c for c in now if c is not None and c != OUTSIDE})
        if have:
            cid = have[0]
        elif now and all(c == OUTSIDE for c in now):
            cid = OUTSIDE          # linking two tracks both flagged outside keeps them outside
        else:
            cid = max(used, default=0) + 1
        if cid != OUTSIDE:
            used.add(cid)
        # linking two groups re-labels both, not just the clicked members
        merge = set(have)
        for s, m in a.items():
            for k, c in list(m.items()):
                if c in merge:
                    m[k] = cid
        for s, k in items:
            a.setdefault(s, {})[k] = cid
    elif kind == "identity.outside":
        for s, k in items:
            a.setdefault(s, {})[k] = OUTSIDE


def state_for(host, capture_id: int) -> dict:
    ops = list(host.replay_ops(capture_id, "identity"))
    assign = fold(ops)
    counts = Counter(c for m in assign.values() for c in m.values())
    cids = sorted(c for c in counts if c != OUTSIDE)
    return {"assignments": assign, "lastOp": ops[-1]["id"] if ops else 0,
            "cids": cids, "nextCid": (max(cids) + 1) if cids else 1,
            "counts": {str(c): counts[c] for c in cids + [OUTSIDE]}}


@PLUGIN.route.get("/{capture_id}/state")
def get_state(capture_id: int, request: Request, user: dict = Depends(current_user)):
    return state_for(request.app.state.host, capture_id)


# ---------------------------------------------------------------- problems
# The `Shift`+`Space` walk. A *problem frame* is one showing either a track with
# no identity, or the same identity twice in one camera — which is impossible,
# one person cannot be in two places in the same picture. OUTSIDE is exempt: it
# is a flag, not an identity, so any number of tracks may carry it.
#
def hidden_filter(host, capture_id: int):
    """Is this `(stream, key, layer)` still a track a human should be offered?

    Two different things are being asked here and they have different scopes,
    which is the whole reason this exists as one function:

      **superseded** — a track that was cut or joined is still sitting in the
        *imported* layer, but the edited copy in the derived layer is what
        anyone is actually looking at. Counting the imported copy as
        unidentified would send the walk to frames where nothing is wrong.
        This applies **only to the source layer**.

      **gone** — deleted or purged. Somebody has already decided about it, in
        every layer it appears in.

    Flattening those two into one `{stream: keys}` set is a bug with a long
    fuse, and it shipped. `masks.effective()` states the rule correctly —

        if src and r["layer_id"] == src["id"] and key in shadow.get(stream, set()):

    — and this did not, so a key was dropped from *every* layer. On a capture
    built the ordinary way that is merely wrong-but-quiet: the imported copy is
    skipped (right) and so is the edited copy (wrong), and with 1,813 tracks
    there is always another problem to walk to, so nobody notices.

    On a capture with **no imported layer at all** it is fatal. Every track was
    created in place — which is what the SAM-first workflow on the GPU box
    produces — so `source_layer` is None, the only layer *is* the derived one,
    and every edited track shadows itself out of existence. Shift+Space then
    reports "Nothing left" on a capture full of unidentified tracks, which is
    exactly how it was found.

    Returns a predicate rather than a set, because the layer is half the
    question and a set cannot carry it.
    """
    masks = host.plugins.get("masks")
    shadow: dict[str, set] = {}
    gone: dict[str, set] = {}
    src_id = None
    if masks is not None:
        try:
            mod = sys.modules[masks.module_name]
            doc, _ = host.ctx("masks").doc_get(capture_id, "shadow", default={"streams": {}})
            for s, v in (doc or {}).get("streams", {}).items():
                shadow.setdefault(s, set()).update(str(k) for k in v)
            proj = mod.fold(host.replay_ops(capture_id, "masks"))
            for m in (proj.deleted, proj.purged):
                for s, keys in m.items():
                    gone.setdefault(s, set()).update(str(k) for k in keys)
            src = mod.source_layer(host.db, capture_id)
            src_id = src["id"] if src else None
        except Exception:
            pass

    def hidden(stream: str, key, layer_id: int | None = None) -> bool:
        k = str(key)
        if k in gone.get(stream, ()):
            return True
        # `layer_id is None` means the caller does not know which copy this is.
        # Then the shadow cannot be applied safely in either direction, and not
        # hiding a live track is the better failure of the two.
        return (src_id is not None and layer_id == src_id
                and k in shadow.get(stream, ()))

    return hidden


# The cache is bounded per database. A capture's lock coalesces concurrent
# requests for the same index while SQLite provides a consistent read snapshot.
_PROBLEM_CACHES = WeakKeyDictionary()
_CACHE_LOCK = Lock()


class ProblemIndex:
    def __init__(self):
        self.lock = Lock()
        self.source = {}
        self.mapped = {}
        self.results = OrderedDict()
        self.assign = {}
        self.used_ids = set()
        self.last_identity = 0
        self.identity_version = None
        self.zone_version = None
        self.zones = {}
        self.mask_version = None
        self.hidden = None
        self.revision = None


def _problem_index(host, capture_id):
    with _CACHE_LOCK:
        captures = _PROBLEM_CACHES.setdefault(host, OrderedDict())
        index = captures.get(capture_id)
        if index is None:
            index = captures[capture_id] = ProblemIndex()
        captures.move_to_end(capture_id)
        if len(captures) > 4:
            captures.popitem(last=False)
        return index


@PLUGIN.cleanup
def _forget_capture(ctx, capture_id):
    with _CACHE_LOCK:
        for cache in (_PROBLEM_CACHES, _LIVE):
            captures = cache.get(ctx.host)
            if captures is not None:
                captures.pop(capture_id, None)


def _source_intervals(conn, stream_id, zones, ignore, n_frames, previous=None):
    """Return eligible intervals and object metadata in source-frame order."""
    zone_frames = sorted((int(frame), payload) for frame, payload in zones.items())
    boundaries = [frame for frame, _ in zone_frames]
    decoded_zones = {}
    # Reuse containment before/after an edited zone range when the held zone
    # and mask pair is unchanged. Keep only the pairs used by this build.
    prior_tests = previous or {}
    tests = {}
    payload = "sh.payload" if boundaries else "NULL"
    rows = conn.execute(
        "SELECT o.id, o.layer_id, o.key, o.label, o.last_frame, sh.frame, sh.outside, "
        f"{payload} AS payload FROM objects o JOIN layers l ON l.id=o.layer_id "
        "JOIN shapes sh ON sh.object_id=o.id "
        "WHERE o.stream_id=? AND l.type='mask.rle' ORDER BY o.id, sh.frame", (stream_id,))
    intervals = []
    objects = {}
    for oid, group in groupby(rows, key=lambda row: row["id"]):
        first = held = next(group)
        objects[oid] = first["layer_id"], first["key"], first["label"]
        # Keep one row of lookahead so a mask is held up to the next shape.
        for following in chain(group, (None,)):
            start = max(0, held["frame"])
            end = min(n_frames, following["frame"] if following else first["last_frame"] + 1)
            if not held["outside"] and start < end:
                zi = bisect_right(boundaries, start) - 1
                mask = None
                while start < end:
                    stop = min(end, boundaries[zi + 1]) if zi + 1 < len(boundaries) else end
                    ignored = False
                    if zi >= 0:
                        zone_frame, zone = zone_frames[zi]
                        key = (oid, held["frame"], zone_frame)
                        cached = prior_tests.get(key)
                        if cached is not None and cached[0] == zone:
                            test = cached
                        else:
                            if mask is None:
                                mask = json.loads(held["payload"])
                            ignored = ignore.contains(zone, mask, decoded_zones=decoded_zones)
                            test = (zone, ignored)
                        tests[key] = test
                        ignored = test[1]
                    if not ignored:
                        if intervals and intervals[-1][2] == oid and intervals[-1][1] == start:
                            intervals[-1] = (intervals[-1][0], stop, oid)
                        else:
                            intervals.append((start, stop, oid))
                    start = stop
                    zi += 1
            held = following
    return intervals, objects, tests


def _map_events(intervals, frame_map, n_frames):
    if not intervals:
        return []
    if frame_map:
        frames = np.frombuffer(frame_map, dtype="<i4")
        endpoints = np.asarray([(a, b) for a, b, _ in intervals])
        mapped = frames.searchsorted(endpoints)
        if len(frames) < n_frames:
            mapped[endpoints > frames[-1]] = n_frames
    else:
        mapped = [(a, b) for a, b, _ in intervals]
    events = []
    for (a, b), (_, _, oid) in zip(mapped, intervals):
        a, b = int(a), min(int(b), n_frames)
        if a < b:
            events.extend(((a, True, oid), (b, False, oid)))
    return sorted(events)


def _problem_runs(events, objects, n_frames):
    unset = set()
    unset_heap = []
    duplicates = set()
    duplicate_heap = []
    members = defaultdict(set)
    previous = None
    records = []
    for frame, changes in groupby(events, key=lambda event: event[0]):
        if frame >= n_frames:
            break
        for _, starting, oid in changes:
            stream, key, cid = objects[oid]
            if cid is None:
                item = (stream, oid)
                if not starting:
                    unset.discard(item)
                elif item not in unset:
                    unset.add(item)
                    heappush(unset_heap, item)
            else:
                group = (cid, stream)
                active = members[group]
                if not starting:
                    active.discard(oid)
                    if len(active) < 2:
                        duplicates.discard(group)
                else:
                    active.add(oid)
                    if len(active) == 2:
                        duplicates.add(group)
                        heappush(duplicate_heap, group)
        while duplicate_heap and duplicate_heap[0] not in duplicates:
            heappop(duplicate_heap)
        while unset_heap and unset_heap[0] not in unset:
            heappop(unset_heap)
        if duplicate_heap:
            cid, stream = duplicate_heap[0]
            ids = tuple(sorted(members[cid, stream]))
            signature = ("duplicate", cid, ids)
            if signature != previous:
                records.append({"frame": frame, "kind": "duplicate", "cid": cid, "stream": stream,
                                "objects": list(ids), "why": f"id {cid} is on {len(ids)} masks in {stream}"})
        elif unset_heap:
            stream, oid = unset_heap[0]
            signature = ("unset", oid)
            if signature != previous:
                key = objects[oid][1]
                records.append({"frame": frame, "kind": "unset", "stream": stream,
                                "objects": [oid], "why": f"{stream}: track {key} has no identity"})
        else:
            signature = None
        previous = signature
    return [p["frame"] for p in records], records


def _revisions(conn, capture_id):
    return {(row["domain"], row["stream_id"]): row["version"] for row in conn.execute(
        "SELECT domain, stream_id, version FROM problem_revisions WHERE capture_id=?", (capture_id,))}


def _build_problem_runs(host, conn, capture_id, index, versions, layer_id, want, include_hidden):
    n_frames = host.db.scalar("SELECT n_frames FROM captures WHERE id=?", capture_id) or 0
    zone_version = versions.get(("ignore_zones", 0), 0)
    plugin = host.plugins.get("ignore_zones")
    ignore = sys.modules[plugin.module_name] if plugin else None
    if index.zone_version != zone_version:
        index.zones = ignore.state_for(host, capture_id)["zones"] if ignore else {}
        index.zone_version = zone_version
    identity_version = (versions.get(("identity", 0), 0), versions.get(("identity_replay", 0), 0))
    if identity_version != index.identity_version:
        if index.identity_version is None or identity_version[1] != index.identity_version[1]:
            index.last_identity = 0
            index.assign = {}
            index.used_ids = set()
        for op in host.replay_ops(capture_id, "identity", index.last_identity):
            _apply_op(op, index.assign, index.used_ids)
            index.last_identity = op["id"]
        index.identity_version = identity_version
    mask_version = (versions.get(("masks", 0), 0), versions.get(("layers", 0), 0))
    if mask_version != index.mask_version:
        index.hidden = hidden_filter(host, capture_id)
        index.mask_version = mask_version
    events = []
    objects = {}
    spans = 0
    streams = host.db.all(
        "SELECT id,key,n_frames,frame_map,enabled FROM streams WHERE capture_id=?", capture_id)
    stream_ids = {st["id"] for st in streams}
    for cache in (index.source, index.mapped):
        for sid in cache.keys() - stream_ids:
            del cache[sid]
    for st in streams:
        if not (st["enabled"] or include_hidden):
            continue
        sid, stream = st["id"], st["key"]
        zones = index.zones.get(stream, {})
        source_frames = st["n_frames"] or (
            int(np.frombuffer(st["frame_map"], dtype="<i4")[-1]) + 1 if st["frame_map"] else n_frames)
        geometry = (versions.get(("geometry", sid), 0), versions.get(("layers", 0), 0), source_frames)
        cached = index.source.get(sid)
        if cached is None or cached[0] != geometry or cached[1] != zones:
            previous = cached[4] if cached and cached[0] == geometry else None
            source, tracks, tests = _source_intervals(conn, sid, zones, ignore, source_frames, previous)
            cached = index.source[sid] = (geometry, zones, source, tracks, tests)
            index.mapped.pop(sid, None)
        _, _, source, tracks, _ = cached
        frame_map = st["frame_map"]
        mapped = index.mapped.get(sid)
        if mapped is None or mapped[:2] != (n_frames, frame_map):
            mapped = index.mapped[sid] = (n_frames, frame_map, _map_events(source, frame_map, n_frames))
        allowed = set()
        for oid, (lid, key, label) in tracks.items():
            if (layer_id and lid != layer_id) or index.hidden(stream, key, lid):
                continue
            if not want.allows(label=label, layer_id=lid, stream=stream, key=key):
                continue
            allowed.add(oid)
            cid = index.assign.get(stream, {}).get(key)
            if cid != OUTSIDE:
                objects[oid] = (stream, key, cid)
        spans += sum(1 for _, starting, oid in mapped[2] if starting and oid in allowed)
        events.append((event for event in mapped[2] if event[2] in objects))
    starts, records = _problem_runs(merge(*events), objects, n_frames)
    return starts, records, spans


def scan(host, capture_id: int, layer_id: int = 0, frame: int = 0,
         direction: int = 1, limit: int = 1, filter: str = "",
         include_hidden: bool = False) -> dict:
    """Find nearby problem starts with a binary search over a versioned index."""
    want = ObjectFilter.parse(filter)
    scope = (layer_id, json.dumps(want.to_dict(), sort_keys=True), include_hidden)
    index = _problem_index(host, capture_id)
    conn = host.db.conn()
    with index.lock:
        while True:
            versions = _revisions(conn, capture_id)
            if index.revision != versions:
                index.results.clear()
                index.revision = versions
            result = index.results.get(scope)
            if result is not None:
                index.results.move_to_end(scope)
                break
            own_snapshot = not conn.in_transaction
            if own_snapshot:
                conn.execute("BEGIN")
            try:
                versions = _revisions(conn, capture_id)
                if index.revision != versions:
                    index.results.clear()
                    index.revision = versions
                result = _build_problem_runs(host, conn, capture_id, index, versions, layer_id, want, include_hidden)
            finally:
                if own_snapshot:
                    conn.rollback()
            if versions == _revisions(conn, capture_id):
                index.results[scope] = result
                if len(index.results) > 8:
                    index.results.popitem(last=False)
                break
    starts, records, spans = result
    take = max(1, min(int(limit), 16))
    if direction >= 0:
        pos = bisect_left(starts, frame)
        found = records[pos:pos + take]
    else:
        pos = bisect_right(starts, frame)
        found = records[max(0, pos - take):pos][::-1]
    return {"problems": found, "spans": spans,
            "revision": json.dumps(sorted((domain, sid, version) for (domain, sid), version in versions.items()))}


@PLUGIN.route.get("/{capture_id}/problems")
def problems(capture_id: int, request: Request, layer_id: int = 0, frame: int = 0,
             direction: int = 1, limit: int = 1, filter: str = "",
             include_hidden: bool = False,
             user: dict = Depends(current_user)):
    """`scan`, over HTTP. Everything it decides is in `scan`."""
    return scan(request.app.state.host, capture_id, layer_id=layer_id, frame=frame,
                direction=direction, limit=limit, filter=filter, include_hidden=include_hidden)


# ---------------------------------------------------------------- validator
_LIVE = WeakKeyDictionary()


def live_keys(host, capture_id: int) -> dict[str, set]:
    """{stream: keys of tracks that exist and are on screen right now}.

    Memoised: the validator runs once per queued proposal, and there are a
    thousand of them. Recomputing this for each turned listing the queue into a
    two-second request — and a queue nobody waits for is a queue nobody reads.
    """
    ver = {key: rev for key, rev in _revisions(host.db.conn(), capture_id).items()
           if key[0] in ("geometry", "layers", "masks", "timeline")}
    with _CACHE_LOCK:
        captures = _LIVE.setdefault(host, OrderedDict())
        hit = captures.get(capture_id)
        if hit:
            captures.move_to_end(capture_id)
    if hit and hit[0] == ver:
        return hit[1]
    hidden = hidden_filter(host, capture_id)
    out: dict[str, set] = {}
    # `o.layer_id` is selected because the shadow only applies to the imported
    # copy. Without it every edited track counts as gone, the validator then
    # refuses identity ops that name a perfectly live track, and the person is
    # told their track "is no longer there" while they are looking at it.
    for r in host.db.all(
            "SELECT s.key AS stream, o.key AS okey, o.layer_id AS lid FROM objects o "
            "JOIN streams s ON s.id=o.stream_id JOIN layers l ON l.id=o.layer_id "
            "WHERE l.capture_id=? AND l.type='mask.rle'", capture_id):
        key = str(r["okey"])
        if hidden(r["stream"], key, r["lid"]):
            continue
        out.setdefault(r["stream"], set()).add(key)
    with _CACHE_LOCK:
        captures[capture_id] = (ver, out)
        if len(captures) > 8:
            captures.popitem(last=False)
    return out


@PLUGIN.validator("link", "assign", "clear", "outside")
def still_applies(host, capture_id: int, payload: dict) -> str | None:
    """An identity op names tracks. If they have since been cut, joined away or
    deleted, accepting it would write an assignment onto a key nothing points
    at — silent, invisible, and impossible to notice later."""
    live = live_keys(host, capture_id)
    gone = [f"{s}/{k}" for s, k in (payload.get("items") or [])
            if str(k) not in live.get(str(s), ())]
    if not gone:
        return None
    return (f"{gone[0]} no longer exists" if len(gone) == 1
            else f"{len(gone)} of these tracks no longer exist ({', '.join(gone[:3])})")


# ------------------------------------------------------------------- import
@PLUGIN.importer(
    "consistent_ids", title="Import consistent_ids.json",
    params={"capture_id": {"type": "capture", "required": True},
            "path": {"type": "string", "label": "Path to consistent_ids_<stamp>.json",
                     "description": "Leave blank to look beside sync_id_ui/ for this capture's stamp."}})
def import_ids(ctx):
    """Bring existing hand-made work in as ops, so history starts where the
    desktop tool left off instead of at zero."""
    cid = int(ctx.params["capture_id"])
    cap = ctx.db.one("SELECT * FROM captures WHERE id=?", cid)
    stamp = json.loads(cap["config"]).get("stamp") or cap["key"]
    path = ctx.params.get("path") or ""
    if not path:
        root = Path(__file__).resolve().parents[3]
        for cand in (root / "sync_id_ui" / f"consistent_ids_{stamp}.json",
                     root / "sync_id_ui" / "consistent_ids.json"):
            if cand.exists():
                path = str(cand)
                break
    if not path or not Path(path).exists():
        raise FileNotFoundError("no consistent_ids file found — give an explicit path")
    doc = json.loads(Path(path).read_text())
    assign = doc.get("assignments") or doc
    by_cid: dict[int, list] = {}
    for stream, m in assign.items():
        for key, c in m.items():
            by_cid.setdefault(int(c), []).append([stream, str(key)])
    for i, (c, items) in enumerate(sorted(by_cid.items())):
        ctx.check()
        ctx.emit_op(cid, "assign", {"items": items, "cid": c, "imported_from": Path(path).name})
        ctx.progress((i + 1) / len(by_cid), f"id {c}: {len(items)} tracks")
    n = sum(len(v) for v in by_cid.values())
    return {"identities": len(by_cid), "tracks": n,
            "message": f"{len(by_cid)} identities over {n} tracks from {Path(path).name}"}


@PLUGIN.exporter(
    "consistent_ids", title="Export consistent_ids.json",
    params={"capture_id": {"type": "capture", "required": True}})
def export_ids(ctx):
    """Writes into quorum's own export directory. Nothing this server does ever
    overwrites a file the desktop tools own."""
    cid = int(ctx.params["capture_id"])
    cap = ctx.db.one("SELECT * FROM captures WHERE id=?", cid)
    stamp = json.loads(cap["config"]).get("stamp") or cap["key"]
    st = state_for(ctx.host, cid)
    out = ctx.cfg.data_dir / "exports"
    out.mkdir(parents=True, exist_ok=True)
    p = out / f"consistent_ids_{stamp}.json"
    p.write_text(json.dumps({"assignments": st["assignments"]}, indent=1, sort_keys=True))
    return {"path": str(p), "identities": len(st["cids"]),
            "message": f"{len(st['cids'])} identities → {p}"}


# ------------------------------------------------------------- a generator
@PLUGIN.job(
    "link_gaps", title="Suggest re-links after a gap",
    params={"capture_id": {"type": "capture", "required": True},
            "layer_id": {"type": "integer", "label": "Mask layer id", "required": True},
            "max_gap": {"type": "integer", "default": 60,
                        "label": "Largest gap to bridge (source frames)"},
            "max_move": {"type": "number", "default": 1.2,
                         "label": "Allowed drift, in box widths"}},
    description="Within one camera: a track that ends where another begins, a moment later, "
                "is usually the same person. Emits proposals — it never assigns anything.")
def link_gaps(ctx):
    """A deliberately small generator, here to prove the whole path from a
    machine opinion to a human decision exists. It uses only the boxes the masks
    already carry: no calibration, no model, nothing that has to be right about
    the world. A stronger generator (the voxel carve, which can link *across*
    cameras rather than only within one) is a drop-in replacement — same output
    shape, same queue, same accept button."""
    cid = int(ctx.params["capture_id"])
    lid = int(ctx.params["layer_id"])
    max_gap = int(ctx.params.get("max_gap") or 60)
    max_move = float(ctx.params.get("max_move") or 1.2)

    streams = ctx.db.all("SELECT * FROM streams WHERE capture_id=? ORDER BY idx", cid)
    # never propose a link between tracks a human already cut apart, joined or
    # deleted — a generator that argues with decisions already made is worse
    # than one that stays quiet
    hidden = hidden_filter(ctx.host, cid)
    props = []
    for si, st in enumerate(streams):
        ctx.check()
        objs = [dict(r) for r in ctx.db.all(
            "SELECT id, key, first_frame, last_frame FROM objects "
            "WHERE layer_id=? AND stream_id=? ORDER BY first_frame", lid, st["id"])
            if not hidden(st["key"], r["key"], lid)]
        edge = {}
        for o in objs:
            for which, frame in (("first", o["first_frame"]), ("last", o["last_frame"])):
                r = ctx.db.one("SELECT payload FROM shapes WHERE object_id=? AND frame=?",
                               o["id"], frame)
                if r:
                    edge[(o["id"], which)] = json.loads(r["payload"]).get("box")
        for i, a in enumerate(objs):
            for b in objs[i + 1:]:
                gap = b["first_frame"] - a["last_frame"]
                if gap <= 0:
                    continue
                if gap > max_gap:
                    break                      # objs is sorted by first_frame
                ba, bb = edge.get((a["id"], "last")), edge.get((b["id"], "first"))
                if not ba or not bb:
                    continue
                ca = (ba[0] + ba[2] / 2, ba[1] + ba[3] / 2)
                cb = (bb[0] + bb[2] / 2, bb[1] + bb[3] / 2)
                w = max(ba[2], bb[2], 1)
                move = ((ca[0] - cb[0]) ** 2 + (ca[1] - cb[1]) ** 2) ** 0.5 / w
                if move > max_move:
                    continue
                area_a, area_b = ba[2] * ba[3], bb[2] * bb[3]
                size = min(area_a, area_b) / max(area_a, area_b, 1)
                conf = max(0.0, min(1.0, (1 - gap / max_gap) * 0.5
                                    + (1 - move / max_move) * 0.35 + size * 0.15))
                props.append({
                    "kind": "identity.link",
                    "payload": {"items": [[st["key"], a["key"]], [st["key"], b["key"]]]},
                    "title": f"{st['key']}: link {a['key']} → {b['key']}",
                    "confidence": round(conf, 3),
                    "support": {"gap_frames": int(gap), "drift_box_widths": round(move, 2),
                                "size_ratio": round(size, 2), "stream": st["key"]},
                    "focus": {"stream_frame": int(b["first_frame"]), "stream": st["key"],
                              "objects": [a["id"], b["id"]]},
                    "note": "same camera, short gap, the box barely moved",
                })
        ctx.progress((si + 1) / len(streams), f"{st['key']}: {len(props)} candidate(s) so far")

    proposals = ctx.host.plugins.get("proposals")
    if proposals is None:
        raise RuntimeError("the proposals plugin is not installed, so there is nowhere to put these")
    added = sys.modules[proposals.module_name].add(ctx.host, cid, "identity.link_gaps", props)
    return {"found": len(props), "added": added,
            "message": f"{added} new proposal(s) from {len(props)} candidate link(s)"}
