# Recent Quorum optimizations

This document explains the performance and related reliability changes on the
`handoff` branch from `36174ff` (September 7, 2026) through `b123d75`
(December 16, 2026). It groups changes by workflow rather than listing every
commit: feature additions and unrelated bug fixes are outside this scope.
The earlier [performance and UX document](PERFORMANCE-AND-UX-OPTIMIZATIONS.md)
provides more detail on the September identity and editing changes; its live
network and GPU measurements describe that historical audit, not necessarily
the current environment.

## At a glance

| Area | What changed | Expected effect |
| --- | --- | --- |
| Mask delivery | Omit unused mask payloads for outside keyframes. | Smaller responses and less JSON work. |
| Identity review | Search bounded batches, prefetch nearby results, and reuse per-stream ignore-zone state. | Less waiting for problem navigation and fewer redundant queries. |
| Editing | Update simple edits locally and reload only affected layer data. | Faster feedback and lower browser memory pressure. |
| SAM | Batch prompt submission and tracking frames; avoid full layer reloads. | Fewer model calls, bounded GPU allocations, and lower client memory use. |
| Actions | Index annotations by track and walk sorted shapes once. | Less repeated work while drawing overlays and preparing spans. |
| Model services | Start model workers on demand and stop them after inactivity. | Idle workers release GPU memory, at the cost of a cold start. |
| Playback | Prefetch masks, coordinate stepping and cameras, and preserve source timing. | More reliable alignment between pictures and annotations. |

These are implementation-level expectations, not new benchmark results. Actual
speed and memory savings depend on capture size, hardware, and network latency.

## Smaller mask responses

Commit `36174ff` changes layer frame responses so an `outside` keyframe retains
its flag and position but sends a null payload. The renderer needs the flag to
know that the object has disappeared; it does not need the mask pixels. This
also avoids parsing that payload on the server and sending and parsing it in
the browser. Removing the whole keyframe would be incorrect because an older
mask could then appear again.

The commit reports one representative capture where a 45-frame response fell
from 4,931,774 to 1,324,618 bytes uncompressed, and from 601,849 to 167,566
bytes gzipped. Those are historical measurements for that capture, not a
universal reduction.

## Identity review

The September changes (`da9d061`, `318b4d9`, `8afdf8c`, `e9a62bd`,
`6556f94`, and `aeaea36`) replace exhaustive problem-list requests with bounded,
ordered searches and small browser-side batches. Nearby results are prefetched
and refilled after relevant edits, so navigation can often use a cached result.
Visibility calculations are cached with the relevant capture, layer, and stream
scope. Hidden cameras can be excluded. Cache invalidation differs by edit:
structural changes require a fresh view, while a delete can remove affected
candidates locally. Stale targets are checked and can trigger a fresh search.
This reduces unnecessary work without claiming that the browser cache is the
source of truth.

Commit `1adc039` further reduces scan work. Identity counts are accumulated in
one pass using a counter instead of rescanning all assignments for each ID.
Ignore-zone state is read once per scan, and the active zone is resolved once
per stream at a scan position. Shape payloads are queried only when there is an
active zone to test. This matters most for captures with many tracks or scan
positions; scans still have to inspect the relevant spans and zone geometry.
See `plugins/identity/plugin.py`.

## Editing and browser memory

For delete and restore, `c67fe4e` updates the local display immediately and
then sends the persistent operation. If the request fails, the client reloads
authoritative state. This improves perceived responsiveness; the edit is saved
only when the backend succeeds. Earlier changes also recognize a client's own
WebSocket operation echo to avoid duplicate rebuild work, and reload the
changed derived layer instead of the entire capture when possible (`cf420d6`,
`6556f94`). Structural edits still require appropriate data refreshes.

Commit `c99f23d` applies targeted layer reloads to SAM-created tracks and
keyframes. On the first edit, the browser refreshes the small layer catalogue to
find the new derived layer, while retaining existing stream data and the large
imported layer index. This avoids temporarily holding replacement copies of
large indexes and mask windows. If the response does not identify a usable
layer, the code falls back to a full reload. See `plugins/sam/web/sam.js` and
`web/core/app.js`.

## SAM inference and tracking

### Fewer requests for interactive prompts

With `cf420d6`, positive and negative prompt points accumulate locally. The
user submits them together with **Send prompts** or Ctrl+Enter, rather than
sending an inference request for every click. The result is a preview; Enter
commits it as a mask edit. This is especially useful when network round trips
or model inference are expensive, though each explicit submission still invokes
SAM.

### Bounded tracking batches

Commit `db2c659` breaks remote tracking into overlapping batches. The default
is 12 frames per batch, controlled by the SAM plugin setting
`track_batch_frames` (minimum effective size 2); `track_timeout` defaults to
180 seconds per request. Each batch uses the previous batch's final mask as its
seed and overlaps by one frame; the duplicate overlap result is discarded. If
a seed is lost, remaining results are marked absent instead of repeatedly
submitting an invalid seed. The code checks returned frame counts and reports
progress and errors per batch.

The purpose is to limit the number of image tensors held on the GPU at once,
not to guarantee a speedup: multiple requests and overlap add overhead. Quorum
still extracts the requested JPEGs before sending the batches, so this change
does not bound all host-side frame memory. See `plugins/sam/plugin.py`.

### Frame extraction accuracy

Commit `e096993` retains a single decode pass for a run of requested frames,
but identifies a frame using both its timestamp and its position within a
same-timestamp group. It checks the number of decoded frames in each group and
fails if it cannot match them, rather than silently propagating masks onto the
wrong pictures. FFmpeg logging goes to a temporary file to avoid filling a
pipe while the process is running. These are accuracy and robustness changes;
the extra validation and decoding do not imply a speedup. See
`plugins/sam/frames.py`.

## Action annotation work

![Actions tab with interval controls](screenshots/actions-tab.png)

*Current Actions tab using camera 3 footage from `session_20261002_230400`.
The selected rectangular track is illustrative, and the default action label is
not a model prediction. The model service is not connected in this isolated demo.*

Commit `1adc039` builds a browser-side map of action annotations keyed by
stream and track when action state loads. Overlay drawing and selected-track
views look up the relevant annotations rather than filtering the entire list
for each visible object. The drawing path also exits early when there are no
annotations or prediction and reuses the mapped source frame per object.

On the backend, action span construction advances through sorted shapes once
while visiting sorted cut points, instead of searching backward through the
shapes for every cut. This avoids repeated searches when ignore zones affect a
track. The index costs some browser memory and is rebuilt when state is loaded;
its benefit grows with the number of annotations and visible tracks. See
`plugins/actions/web/actions.js` and `plugins/actions/tracks.py`.

## Idle model workers and GPU memory

Commit `2dc5b6a` introduces a lightweight gateway for the SAM and InternVideo2
host launchers (`scripts/model-service-proxy.py`). It keeps the HTTP endpoint
available, starts a worker on a real model request, and stops the worker after
an idle period. The default is 600 seconds, configurable with
`SAM_IDLE_SECONDS` or `INTERNVIDEO_IDLE_SECONDS`; set the relevant value to
`0` to disable idle shutdown. Health checks and SAM's empty availability probe
do not start a worker. Active requests and nonterminal SAM auto jobs prevent
idle shutdown; job status is tracked by the gateway.

Stopping the process releases its GPU allocations and process resources. A
later request pays the worker and model initialization cost again. A healthy
endpoint with `loaded: false` therefore means the gateway is available, not
that inference is already warmed up. When the service servers run directly,
they also support lazy model loading and idle unloading in-process. GPU locks
coordinate loading, inference, and unloading. See the host launcher scripts and
`plugins/actions/README.md` for configuration.

## Playback and alignment

![Playback and frame navigation controls](screenshots/playback-controls.png)

*Current playback controls, including frame stepping, play, frame jump, and speed.*

The September playback changes (`e91c335` and `1ae825d`) keep a window of mask
data ahead of the playhead, coalesce requests, and use the latest requested
step target. A frame step waits for required mask data before committing the
new frame, reducing missing or stale overlays during rapid navigation.

Commits `5785118` and `fe1928c` preserve source timing and timestamp precision
when preparing browser renditions, while using FFmpeg 6-compatible options.
Renditions marked unaligned are regenerated instead of automatically reused.
These changes protect the mapping between source frames and browser video;
they are primarily correctness and compatibility improvements.

Commit `b123d75` improves multi-camera synchronization: playback prefers a
video that is actually playing rather than one waiting for data, corrects
larger drift by seeking sooner, and rechecks a replacement rendition against
the current playhead before showing it. Stills are hidden during playback when
they cannot follow the clock, and stale still responses are invalidated. These
choices prevent old pictures from being shown under current masks, although a
camera without playable video may temporarily be blank. See
`web/core/media.js`.

## Validation and limits

The relevant commits include automated coverage for identity scanning, action
overlays, model gateway behavior, media synchronization, and SAM frame
alignment. This document is based on the commit history and code; it does not
claim a new benchmark or a fresh full test run. Network latency, model cold
starts, video decoding, and the size of a capture can still dominate individual
operations.
