"""Action intervals, exact crops over HTTP, review, gaps and dataset semantics."""
import base64
import csv
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
from PIL import Image
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from quorum.api.app import create_app
from quorum.config import Config
from quorum.sdk import Cancelled, JobContext, Writer


class Stub(BaseHTTPRequestHandler):
    seen = []
    other = False
    winner = "using_phone"

    def log_message(self, *args):
        pass

    def reply(self, body):
        data = json.dumps(body).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

    def do_GET(self):
        self.reply({"ready": True, "model": "InternVideo2-Stage2-1B-224p-f4"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path == "/predict" and len(body["images"]) == 4
        for image in body["images"]:
            with Image.open(io.BytesIO(base64.b64decode(image))) as im:
                assert im.size == (224, 224)
        Stub.seen.append(body)
        scores = {k: .1 for k in body["prompts"]}
        scores["other" if Stub.other else Stub.winner] = .55
        self.reply({"model": "InternVideo2-Stage2-1B-224p-f4", "scores": scores})


@contextmanager
def fixture():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cfg = Config(data_dir=root, db_path=root / "q.db", blob_dir=root / "blobs",
                     upload_dir=root / "uploads", cache_dir=root / "cache", media_roots=[root])
        for directory in (cfg.blob_dir, cfg.upload_dir, cfg.cache_dir):
            directory.mkdir()
        app = create_app(cfg)
        host = app.state.host
        assert not host.plugin_problems, host.plugin_problems
        module = sys.modules[host.plugins["actions"].module_name]
        video = root / "source.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=10:d=4", "-c:v", "libx264", str(video)], check=True)
        w = Writer(host, host.plugins["masks"])
        cid = host.db.insert("captures", key="test_actions", name="test", provider="test", config="{}", layout="{}", n_frames=40, fps=10, created=0)
        sid = w.stream(cid, key="cam1", idx=0, width=64, height=64, n_frames=40,
                       timestamps=np.arange(40, dtype=np.int64) * 100000, media={"path": str(video)})
        lid = w.layer(cid, key="tracks", name="Tracks", type="mask.rle", provenance="human")
        w.objects(lid, sid, [{"key": "worker", "label": "person", "frames": [
            {"frame": 0, "outside": 0, "payload": {"box": [8, 10, 20, 30], "rle": "0,600"}},
            {"frame": 20, "outside": 0, "payload": {"box": [20, 10, 20, 30], "rle": "0,600"}},
            {"frame": 39, "outside": 0, "payload": {"box": [20, 10, 20, 30], "rle": "0,600"}},
        ]}])
        server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        Stub.seen = []; Stub.other = False; Stub.winner = "using_phone"
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        host.plugins["actions"].settings["url"] = f"http://127.0.0.1:{server.server_port}"
        with TestClient(app) as client:
            try:
                yield host, module, cid, client
            finally:
                server.shutdown(); server.server_close(); host.jobs.pool.shutdown(wait=True)


def payload(start=0, end=30):
    return {"stream": "cam1", "track": "worker", "start_frame": start, "end_frame": end, "label": "using_phone"}


def ctx(host, cid, params=None):
    return JobContext(host, host.plugins["actions"], "fixture", params or {}, cid, "reviewer")


def test_manual_intervals_update_delete_undo_and_invalid_api():
    with fixture() as (host, mod, cid, client):
        path = f"/api/p/actions/{cid}"
        response = client.post(path + "/annotations", json=payload())
        assert response.status_code == 200, response.text
        a = response.json()["op"]["payload"]
        assert len(mod.state_for(host, cid)) == 1
        changed = {**a, "label": "cleaning_table", "end_frame": 20}
        assert client.post(path + "/annotations", json=changed).status_code == 200
        assert mod.state_for(host, cid)[0]["label"] == "cleaning_table"
        deleted = client.delete(path + "/annotations/" + a["id"]).json()["op"]
        assert mod.state_for(host, cid) == []
        host.set_undone(cid, deleted["id"], True, "reviewer")
        assert mod.state_for(host, cid)[0]["end_frame"] == 20
        for bad in [{**payload(), "start_frame": True}, payload(20, 10), payload(0, 41), {**payload(), "track": "missing"}]:
            assert client.post(path + "/annotations", json=bad).status_code == 400
        # The generic op API cannot bypass the plugin's validation.
        assert client.post(f"/api/captures/{cid}/ops", json={"kind": "actions.set", "payload": payload(30, 10)}).status_code == 409


def test_inference_posts_four_moving_worker_crops_and_never_saves():
    with fixture() as (host, mod, cid, client):
        result = mod.recognize(ctx(host, cid), payload(0, 40))
        assert result["label"] == "using_phone"
        assert result["evidence"]["frames"] == [5, 15, 25, 35]
        assert result["evidence"]["boxes_xywh"][0][0] == 8
        assert result["evidence"]["boxes_xywh"][-1][0] == 20
        assert len(Stub.seen) == 1 and mod.state_for(host, cid) == []
        # A later mask edit must make old predictions inapplicable.
        oid = result["object_id"]
        host.db.run("UPDATE shapes SET payload=? WHERE object_id=? AND frame=20", json.dumps({"box": [1, 1, 3, 3]}), oid)
        assert "changed" in mod.validate_proposal(host, cid, {**result, "id": "preview"})


def test_auto_proposals_acceptance_dedup_abstention_and_cancel():
    with fixture() as (host, mod, cid, client):
        context = ctx(host, cid, {"window_seconds": 2, "stride_seconds": 2})
        result = mod.auto_job(context)
        assert result["proposals"] == 2 and mod.state_for(host, cid) == []
        assert mod.auto_job(context)["proposals"] == 0
        queue = client.get(f"/api/p/proposals/{cid}").json()["items"]
        accepted = client.post(f"/api/p/proposals/{cid}/{queue[0]['id']}/accept", json={})
        assert accepted.status_code == 200, accepted.text
        assert mod.state_for(host, cid)[0]["actor"] == "local"
        Stub.other = True
        assert mod.auto_job(context)["proposals"] == 0
        context.cancel()
        try:
            mod.auto_job(context)
            assert False, "cancelled scan continued"
        except Cancelled:
            pass


def test_visible_gaps_and_recorder_outages_end_windows():
    with fixture() as (host, mod, cid, client):
        o, st, shapes = mod.tracks.resolve(host, cid, "cam1", "worker")
        shapes.insert(1, {"frame": 10, "outside": 1, "payload": {"box": [8, 10, 20, 30]}})
        spans = mod.tracks.visible_spans(o, st, shapes)
        assert spans == [[0, 10], [20, 40]]
        stamps = np.arange(40, dtype=np.int64) * 100000
        stamps[20:] += 10000000
        st["timestamps"] = stamps.tobytes()
        windows = list(mod.windows(st, [[0, 40]], 5, 5, 1))
        assert windows == [(0, 20), (20, 40)], windows
        assert abs(mod.tracks.end_time(stamps, 20) - 2) < 1e-6
        host.db.run("UPDATE streams SET timestamps=? WHERE id=?", stamps.tobytes(), st["id"])
        response = client.post(f"/api/p/actions/{cid}/annotations", json=payload(0, 40))
        assert response.status_code == 400 and "outage" in response.text


def test_all_exports_have_track_ids_exclusive_boundaries_and_custom_labels():
    with fixture() as (host, mod, cid, client):
        client.post(f"/api/p/actions/{cid}/annotations", json=payload(0, 20))
        result = mod.export_dataset(ctx(host, cid))
        out = Path(result["dir"])
        manifest = json.loads((out / "manifest.json").read_text())
        video_id = next(iter(manifest["videos"]))
        rows = list(csv.reader((out / "ava.csv").open()))
        assert len(rows) == 2 and [int(r[1]) for r in rows] == [0, 1]
        assert all(len(r) == 8 and r[0] == video_id for r in rows)
        assert rows[0][2:6] == ["0.125000", "0.156250", "0.437500", "0.625000"]
        assert int(rows[0][6]) == manifest["labels"]["using_phone"]
        temporal = json.loads((out / "activitynet.json").read_text())["database"][video_id]["annotations"][0]
        assert temporal["segment"] == [0, 2] and temporal["track_id"] == "worker"
        root = ET.parse(out / (video_id + ".xml")).getroot()
        boxes = root.findall("track/box")
        assert len(boxes) == 21 and boxes[-1].get("frame") == "20" and boxes[-1].get("outside") == "1"
        assert boxes[0].find("attribute[@name='track_id']").text == "worker"


def test_settings_versions_and_model_contract_validation():
    with fixture() as (host, mod, cid, client):
        path = f"/api/p/actions/{cid}"
        assert client.get(path + "/status").json()["ok"]
        settings = client.get(path + "/state").json()["settings"]
        assert client.put(path + "/settings", json={**settings, "url": "file:///tmp/model"}).status_code == 400
        assert client.put(path + "/settings", json=settings).status_code == 200
        assert client.put(path + "/settings", json=settings).status_code == 409
        for scores in [{"using_phone": .5}, {k: float('nan') for k in mod.schema.PROMPTS}]:
            try:
                mod.schema.prediction({"model": mod.schema.MODEL, "scores": scores}, mod.schema.PROMPTS)
                assert False, "malformed model scores accepted"
            except ValueError:
                pass


def test_custom_action_is_recognized_saved_and_exported():
    with fixture() as (host, mod, cid, client):
        path = f"/api/p/actions/{cid}"
        initial = client.get(path + "/state").json()["settings"]
        prompts = {**initial["prompts"], "making_coffee": ["A person is making coffee."]}
        response = client.put(path + "/settings", json={**initial, "prompts": prompts})
        assert response.status_code == 200, response.text
        assert client.get(path + "/state").json()["settings"]["prompts"] == prompts
        assert client.put(path + "/settings", json={**initial, "prompts": prompts}).status_code == 409
        Stub.winner = "making_coffee"
        result = mod.recognize(ctx(host, cid), payload(0, 40))
        assert result["label"] == "making_coffee"
        assert Stub.seen[-1]["prompts"]["making_coffee"] == ["A person is making coffee."]
        saved = client.post(path + "/annotations", json={**payload(0, 40), "label": result["label"], "evidence": result["evidence"]})
        assert saved.status_code == 200, saved.text
        assert mod.state_for(host, cid)[0]["stale_reason"] is None
        out = Path(mod.export_dataset(ctx(host, cid))["dir"])
        manifest = json.loads((out / "manifest.json").read_text())
        assert "making_coffee" in manifest["labels"]
        assert manifest["annotations"][0]["label"] == "making_coffee"


def test_custom_action_vocabulary_limits_are_enforced():
    with fixture() as (host, mod, cid, client):
        path = f"/api/p/actions/{cid}"
        initial = client.get(path + "/state").json()["settings"]
        for invalid in [
            {**initial["prompts"], "making coffee": ["Making coffee"]},
            {**initial["prompts"], "making_coffee": [""]},
            {**initial["prompts"], "making_coffee": ["x" * 501]},
            {**initial["prompts"], **{f"action_{i}": ["A person acts."] for i in range(28)}},
        ]:
            response = client.put(path + "/settings", json={**initial, "prompts": invalid})
            assert response.status_code == 400, response.text
        assert client.get(path + "/state").json()["settings"] == initial


def test_jobs_api_and_downloadable_export():
    with fixture() as (host, mod, cid, client):
        def job(kind, params):
            r = client.post('/api/jobs', json={"plugin": "actions", "kind": kind, "params": params, "capture_id": cid})
            assert r.status_code == 200, r.text
            jid = r.json()["job"]["id"]
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                result = client.get('/api/jobs/' + jid).json()["job"]
                if result["state"] in ("done", "failed", "cancelled"):
                    assert result["state"] == "done", result
                    return result["result"]
                time.sleep(.02)
            raise AssertionError("job timed out")
        result = job('recognize', payload(0, 40))
        assert len(result["prediction"]["preview_images"]) == 4
        assert mod.state_for(host, cid) == []
        assert client.post(f'/api/p/actions/{cid}/annotations', json=payload()).status_code == 200
        exported = job('export:dataset', {})
        response = client.get('/api/exports/download', params={"path": exported["download_path"]})
        assert response.status_code == 200 and response.content[:2] == b'PK'


def test_ignore_zone_splits_action_annotation_scope():
    with fixture() as (host, mod, cid, client):
        host.append_op(cid, 'ignore_zones.set', {"stream": "cam1", "frame": 10,
            "payload": {"box": [0, 0, 64, 64], "rle": "0,4096"}}, 'reviewer')
        host.append_op(cid, 'ignore_zones.set', {"stream": "cam1", "frame": 20,
            "payload": {"box": [0, 0, 64, 64], "rle": "4096"}}, 'reviewer')
        o, st, shapes = mod.tracks.resolve(host, cid, 'cam1', 'worker')
        assert mod.tracks.annotation_spans(host, cid, o, st, shapes) == [[0, 10], [20, 40]]
        r = client.post(f'/api/p/actions/{cid}/annotations', json=payload(0, 30))
        assert r.status_code == 400 and 'ignore zone' in r.text


def test_short_intervals_and_stale_annotations_are_exported_honestly():
    with fixture() as (host, mod, cid, client):
        client.post(f'/api/p/actions/{cid}/annotations', json=payload(2, 4))
        result = mod.export_dataset(ctx(host, cid))
        out = Path(result['dir'])
        assert (out / 'ava.csv').read_text() == ''
        database = json.loads((out / 'activitynet.json').read_text())['database']
        assert next(iter(database.values()))['annotations'][0]['segment'] == [.2, .4]
        host.db.run('DELETE FROM objects WHERE key=?', 'worker')
        second = ctx(host, cid); second.job_id = 'stale_export'
        result = mod.export_dataset(second)
        manifest = json.loads((Path(result['dir']) / 'manifest.json').read_text())
        assert manifest['annotations'] == [] and len(manifest['excluded_stale']) == 1


if __name__ == "__main__":
    tests = [f for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failures = 0
    for test in tests:
        try:
            test()
            print("  ok  ", test.__name__)
        except Exception:
            import traceback
            traceback.print_exc()
            failures += 1
    print(f"{len(tests) - failures}/{len(tests)} passed")
    raise SystemExit(bool(failures))
