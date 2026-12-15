# Track action annotation with InternVideo2

The **Actions** workspace attaches action intervals to existing camera-local
tracks. Initial labels are `using_phone`, `cleaning_table`, `mopping`,
`cleaning_floor`, and `other`. Prompts are editable per capture. A worker can
have several action intervals, including overlapping manually reviewed labels.

## Adding actions

In **Actions**, choose **Add action…** and enter a name such as `making coffee`
or `making a burger`. Optionally describe the action in English; otherwise
Quorum creates a description from the name. The action is saved for the current
capture, selected in the annotation form, and included in subsequent interval
recognition and track scans. It is also available for manual labels and dataset
exports. Spaces and hyphens in the name become underscores in the saved label.
A capture can have up to 32 labels, including `other`. Use the same vocabulary
across captures intended for one dataset.

The model ranks descriptions without training on examples of your new action;
a higher similarity does not guarantee that the action occurred. Review the
suggestion and refine its descriptions under **Connection & prompts** if needed.
Changes to action settings made by another user are detected; retry adding the
action after the settings refresh.

## Annotating

1. Create/import person tracks, for example with SAM. Open **Actions**.
2. Alt-click one track. Set start/end in **capture seconds**, or use **Mark
   start** (`[`) and **Mark end** (`]`) while stepping through the video. The
   end is exclusive. **Play interval** plays that selection and stops at its end.
3. **Recognize interval** runs a background job. The model receives four
   square crops following that track's moving box. Review the four actual
   crops, click a crop to inspect its source frame, and compare the rankings.
4. Choose/correct the action and **Save reviewed interval**. You can also label
   manually without a model connection. A saved row reopens for editing; delete
   and undo use the same attributed op history as other annotations.
5. **Scan tracks…** scans the selected track/interval or every `person` track
   in the capture. Choose window/stride, crop scale and cosine/margin thresholds.
   Review its suggestions in **Review**. Accepting saves an action as the
   reviewer; rejecting keeps it out of the dataset. Progress/cancellation are
   available in Actions and Jobs. Completed suggestions survive cancellation;
   a request already executing finishes before cancellation takes effect.
6. **Export AVA / ActivityNet / CVAT…** creates a downloadable ZIP. Completed
   exports remain available in **Data → Exports**, including after a reload.

The default five-second windows and tight `1.1` crop scale follow the local
experiments. `1.55` adds more surrounding context. Inference samples four
presentation times evenly within an interval, finds their exact source-frame
indices, and uses the same duplicate-timestamp-safe extraction as SAM. No
`frame / fps` approximation is used to decode source pixels. Short intervals
can sample the same source frame more than once; the evidence lists all four.

Source-frame intervals are `[start_frame, end_frame)`. Capture-to-source maps
convert the UI marks; existing intervals retain their exact source bounds when
reopened. A track disappearing, an ignore zone, or a recorder outage over one
second ends a model clip. An interval crossing one must be split. An outage
does not extend the previous observed image into ten seconds of invented
activity. Clock-offset edits move the capture display while the action remains
attached to its source frames.

InternVideo2 is a zero-shot prompt ranker. We take the maximum cosine across a
label's prompt variants, as in the cleaning experiment. Scores are not calibrated
action probabilities. Automatic inference proposes the top label only; `other`,
low scores and small margins abstain. It does not overwrite existing reviewed
intervals. Identical reruns deduplicate suggestions. Track/source changes mark
old model evidence as stale; stale actions are reported and excluded from
training exports until reviewed again. The model does not create tracks or
estimate an action boundary inside the selected window.

## Tailscale clients

On this GPU server the model endpoint is **`http://100.95.156.1:32951`** and
Quorum is **`http://100.95.156.1:8600`**. Both require an active Tailscale
connection. Quorum keeps its existing annotator token authentication.
The annotation server is managed by `systemctl --user status quorum` using
`scripts/quorum.service` and the checkout's `.venv` interpreter.
Use `systemctl --user restart quorum` after backend code changes, rather than
starting a second server with `dev.sh` on the same port.

A laptop running its own Quorum can set:

```toml
[plugins.actions]
url = "http://100.95.156.1:32951"
timeout = 180
```

Or use **Actions → Connection & prompts** to save a URL for that capture.
That override wins over `INTERNVIDEO_URL`, which wins over the TOML default.
The annotation server sends only four 224×224 JPEG crops per call, so client
videos do not need to exist on the GPU server and there is no shared-path
requirement. The browser talks to its annotation server, which talks to the model.
Model HTTP requests bypass system proxies, like SAM requests.

Optional service authentication: set the same `INTERNVIDEO_TOKEN` environment
variable on the model service and annotation server. It is sent as an HTTP
Bearer token. Do not put secrets in plugin settings: plugin manifests expose
settings to the client. The supplied service binds only the server's Tailscale
address; the standalone launcher defaults to loopback.

## GPU service

The local service reuses the Stage 2 1B runtime from
`~/Arian/Beeline-CCTV/ML/action/eval_internvideo2_pilot.py` and
`eval_internvideo2_cleaning.py`. Persistent copies of the tested source,
environment and weights live under gitignored `data/models/internvideo2/`;
the running service does not depend on `/tmp` artifacts.

```bash
scripts/internvideo-host-run.sh                   # foreground, loopback default
systemctl --user status quorum-internvideo
systemctl --user restart quorum-internvideo
journalctl --user -u quorum-internvideo -n 50
curl --noproxy '*' http://100.95.156.1:32951/health
```

The enabled user unit is copied from `scripts/quorum-internvideo.service`.
Change its listen address and checkout path when deploying on a different host.
The HTTP gateway starts the model worker on the first prediction and stops it
after 10 minutes idle, releasing the worker's CUDA context as well as its model.
Health checks do not start a worker; `loaded` reports whether the model is
resident. The first request after an unload takes longer. SAM uses the same
worker policy and keeps background job status in the gateway after unloading;
configure its idle period with `SAM_IDLE_SECONDS`.

Launcher environment:

| Variable | Default |
|---|---|
| `INTERNVIDEO_MODEL_DIR` | `data/models/internvideo2` |
| `INTERNVIDEO_PYTHON` | `$INTERNVIDEO_MODEL_DIR/env/bin/python` |
| `INTERNVIDEO_SOURCE` | `$INTERNVIDEO_MODEL_DIR/source` (upstream `multi_modality`) |
| `INTERNVIDEO_CHECKPOINT` | `$INTERNVIDEO_MODEL_DIR/weights/internvideo2_1b_stage2.pth` |
| `INTERNVIDEO_TOKENIZER` | `$INTERNVIDEO_MODEL_DIR/weights/bert-tokenizer` |
| `INTERNVIDEO_CONFIG` | `$INTERNVIDEO_SOURCE/demo/internvideo2_stage2_config.py` |
| `INTERNVIDEO_DEVICE` | `cuda:0` |
| `INTERNVIDEO_IDLE_SECONDS` | `600` (set to `0` to disable unloading) |
| `INTERNVIDEO_LISTEN`, `INTERNVIDEO_PORT` | `127.0.0.1`, `32951` |

For a new model host, use the official
[OpenGVLab demo](https://github.com/OpenGVLab/InternVideo/tree/3965eef16e2dadd0ea6c8d0cc29c8a3039df52e3/InternVideo2/multi_modality)
at commit `3965eef16e2dadd0ea6c8d0cc29c8a3039df52e3`. Apply
[`service/upstream_demo_compat.patch`](service/upstream_demo_compat.patch)
from that checkout's root. This is the same patch saved by the pilot: it makes
FlashAttention/DeepSpeed optional, fixes standalone imports, and skips redundant
BERT pretraining downloads because the full checkpoint supplies those weights.
The launcher sets `INTERNVIDEO2_SKIP_BERT_PRETRAIN=1`.

The tested runtime is Python 3.10, torch 2.3.0 (CUDA 12.1), torchvision 0.18.0,
transformers 4.28.1, timm 1.0.27, OpenCV 4.9.0, einops 0.8.2 and numpy 1.26.4,
with Pillow, scipy and PyYAML. Keep this environment separate from Quorum and
SAM. Supply the official Stage 2 1B checkpoint and a local BERT tokenizer
directory (`vocab.txt` plus tokenizer configs). The server verifies checkpoint
SHA-256 `df8cdbe9c3c9f65fbba777afc9ee6fbf58e6d68c4aec2827cac8e2a98d0a8446`
before loading. Model weights and upstream source are not committed here.
Upstream retains its Apache 2.0 license; a copy accompanies the local runtime.

## Dataset formats

Every export includes `manifest.json` with exact source-frame intervals, track
keys, evidence, reviewers, class IDs, source-video mappings, and a report of
excluded stale annotations. Media bytes are not included. Use the same action
vocabulary across captures/splits to keep the class mapping consistent.
Unannotated time is **unknown**, rather than an automatically inferred negative.

* **AVA CSV**: headerless
  `video_id,timestamp,x1,y1,x2,y2,action_id,person_id`. Source-video integer
  seconds, normalized XYXY boxes and stable actor IDs within each video;
  `action_list.pbtxt` supplies this project's custom class IDs. These are AVA
  format annotations with a custom taxonomy, not the official AVA 80 classes.
  A sub-second interval containing no integer-second timestamp produces no
  AVA row and remains fully represented in the manifest, JSON and XML.
* **ActivityNet JSON**: `version`, `taxonomy`, `database`; entries contain
  `duration`, `subset` and `annotations` with `label` and `segment: [start,end]`.
  `track_id` and `interval_id` are extra metadata. This is the temporal
  projection; use XML or the manifest when actor boxes are required.
* **CVAT XML 1.1**: one file per source video, one action-labeled box track per
  interval. Attributes retain `track_id`, `interval_id` and `note`. Dense boxes
  preserve Quorum's keyframe-hold semantics instead of inventing linearly
  interpolated motion. An outside keyframe marks the exclusive end when it is
  before the final source-frame boundary.

Dataset seconds are relative to the source video's first presentation timestamp,
not capture time and not an assumed camera FPS. The manifest records the origin.
Video IDs are safe generated IDs mapped back to stream names/media in the
manifest. Split is explicitly selected as `training`, `validation`, or `testing`.

Reference schemas: [AVA CSV](https://research.google.com/ava/download.html),
[ActivityNet evaluator](https://github.com/activitynet/ActivityNet/blob/master/Evaluation/eval_detection.py),
[CVAT interpolation XML](https://docs.cvat.ai/docs/dataset_management/formats/format-cvat/#interpolation).

## APIs

Quorum routes require the same bearer token as the rest of Quorum:

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/p/actions/{capture_id}/state` | Reviewed annotations, stale reasons, URL/prompts/settings version |
| GET | `/api/p/actions/{capture_id}/status` | Probe configured model health |
| PUT | `/api/p/actions/{capture_id}/settings` | Save `{url,prompts,version}`; stale version returns 409 |
| POST | `/api/p/actions/{capture_id}/annotations` | Save/update `{id?,stream,track,label,start_frame,end_frame,note?,evidence?}` |
| DELETE | `/api/p/actions/{capture_id}/annotations/{id}` | Append a deletion (undoable) |
| POST | `/api/jobs` | Run `actions` jobs `recognize`, `auto`, `export:dataset` |
| GET | `/api/jobs/{job_id}` | Progress, result/error |
| POST | `/api/jobs/{job_id}/cancel` | Cancel pending work |

Example single-interval job body:

```json
{
  "plugin": "actions", "kind": "recognize", "capture_id": 4,
  "params": {"stream": "cam1", "track": "0", "start_frame": 540,
             "end_frame": 665, "crop_scale": 1.1}
}
```

The result contains `prediction` with rankings, cosine scores, exact sample
frames/timestamps/boxes, crop scale, prompts, track fingerprint and crop previews.
`auto` accepts `tracks: [{stream,track}]` plus optional source-frame bounds, or
scans all `person` tracks (`track_label` can override the label). Defaults:
`window_seconds=5`, `stride_seconds=5`, `min_cosine=0.2`, `min_margin=0.02`.
Exports take `format=all|ava|activitynet|cvat` and `subset=training|validation|testing`.

The model service exposes `GET /health` and `POST /predict`. Prediction input
is `{images: [four base64 224×224 JPEGs], prompts: {label: [English phrases]}}`;
output is `{model,scores,ranking,score_note}`. It accepts no source paths or
arbitrary code. The model ID must be `InternVideo2-Stage2-1B-224p-f4`.

## Validation

```bash
python3 tests/test_actions.py
node tests/test_actions.mjs
tests/run.sh --quick
```

The Python action tests use an actual FFmpeg video and a model-protocol stub to
check moving crops, jobs, review acceptance, cancellation, deduplication, ignored
regions, recorder holes, op validation, undo, settings conflicts, export fields,
short intervals and ZIP downloads. Install Quorum's `test` extra for HTTP tests.
The browser test drives the actual plugin, including capture/source mapping,
preview/save separation, editing, deletion and playback limits. The real GPU
service was also exercised through this pipeline on a local tracked session.
