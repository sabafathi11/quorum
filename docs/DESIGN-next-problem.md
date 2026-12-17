# Fast Next problem navigation

Proposed implementation for the Identity tool, covering Next and Previous.

**Build a sorted list of problem starts and use binary search on each click.**
Keep the expensive part, determining exactly when a mask is visible outside
ignore zones, independent of identity assignments. Most edits then need only
a small in-memory pass over changes in visibility.

## What costs time today

The browser in `plugins/identity/web/identity.js` already prefetches small
batches. On a cache miss, `scan()` in `plugins/identity/plugin.py` reconstructs
state, counts shapes to check the visibility cache, maps and sorts spans, then
sweeps from the beginning. It visits track boundaries and checks every active
object there. A forward request can stop once it has enough results. Backward
requests sweep the entire capture. A four-result limit bounds the response size
but leaves the work to find those results unbounded.

I timed direct calls to `scan(..., limit=4)` against the local SQLite database
opened read-only. These are medians of three calls with the interval cache warm,
excluding HTTP, video seeking and painting. Capture 1 has 15,009 frames, 1,838
tracks, seven cameras and ignore zones on three cameras.

| Starting capture frame | Direction | Capture 1 | Capture 2, no zones |
| --- | --- | ---: | ---: |
| 1 | Next | 134 ms | 62 ms |
| 7,500 | Next | 5,034 ms | 62 ms |
| 14,900 | Next | 8,089 ms | 76 ms |
| 15,000 | Previous | 8,096 ms | 75 ms |

In a separate profile of capture 1 from frame 7,500, the server issued 44,904
individual shape lookups. Containment took 4.61 of 5.12 seconds, including
4.36 seconds decoding run-length encoded masks and zones. Faster SQL alone
would leave most of that cost.

**Feasibility check.** A temporary Python prototype on capture 1 read ordered
shapes, reused decoded zones, and merged adjacent eligible intervals. It took
2.19 seconds to produce 5,310 start/end events at 2,981 distinct positions.
Rebuilding the ordered problem starts after each of 50 simulated assignment
updates took 2.84 ms median and 3.04 ms p95. This measured only the in-memory
sweep. The prototype used this capture's single mask layer, default scope and
one static zone per affected camera. It excluded writes, log replay, cache
management, networking and rendering. Production timings still need verification.

## Navigation rules

- Preserve the existing behavior of stopping once when the selected problem
  appears. A held problem lasting 500 frames produces one stop. A clear gap
  resets it. A different problem taking priority also starts a new run.
- For each camera, consider only visible, eligible masks. Two or more with the
  same assigned ID in that camera form a duplicate. The same ID across cameras
  is valid. ID 200 (Outside) is exempt. Prefer duplicates over unassigned
  tracks, retain deterministic ordering, and return all members of the
  selected duplicate. Reevaluate the winner when a problem is resolved.
- Apply display filters, camera visibility, deleted and purged keys, and
  imported-layer shadowing before deciding which problem wins. A derived copy
  remains eligible when it replaces an imported track.
- A zone suppresses a mask only while it fully contains the foreground under
  the shared `ignore_zones.contains` rule. A partial overlap still counts.
  The current sweep can miss a mask moving out of a zone or a zone shrinking
  while the track stays visible. In a one-track fixture both changes yielded
  an empty list. On capture 1, camera 1, object 2 leaves the zone at capture
  frame 11. The current walk from frame 1 first offers it at frame 14.

## Implementation order

### 1. Make correctness measurable

Add a small frame-by-frame reference implementation in `tests/test_identity.py`
for tiny fixtures only. Resolve each frame as the viewer does in
`web/core/host.js`, apply the shared zone predicate, then collapse consecutive
identical winners. Compare the indexed results against this reference for
every starting frame in both directions and after edits. Preserve the
`/problems` parameters, response fields, inclusive API bounds and limit of 16.
The UI still starts at the current frame plus or minus one.

### 2. Compute eligible intervals once

Build a per-capture, per-stream set of intervals for each mask object.
Keep layer, object ID, track key and label so multiple filter settings can
share it. Store intervals and boundary events, with no per-frame object lists.

1. Stream ordered keyframes from SQLite in batches. Read only frame and
   outside metadata where there is no active zone. For zoned ranges, fetch
   payloads in bulk including the preceding held shape. Avoid a query per
   object per boundary.
2. Merge mask keyframes and zone keyframes in source-frame order. Evaluate
   each distinct held mask and zone pair once. Reuse the decoded zone, retain
   the bounding-box shortcut and share the exact pixel test with
   `plugins/ignore_zones/plugin.py`. Discard decoded masks after use.
3. Merge adjacent eligible segments. Use half-open intervals. An outside
   keyframe ends visibility at its frame. A visible final keyframe ends at
   `last_frame + 1`, matching the viewer. Map both endpoints with lower bounds
   on the stream's frame map. Clamp to the capture and drop empty intervals
   so skipped source frames cannot create phantom stops.
4. Cache sorted start/end events. Prewarm on capture load or after import,
   outside the edit request. Let simultaneous requests share one build.
   Prioritize the active capture and cancel obsolete builds. Measure first
   use separately. If warmup still blocks users, persist the compact intervals
   by data revision so reopening a capture can reuse them.

### 3. Build and query the problem list

For a given layer, normalized object filter and camera scope, sweep the eligible
events once. Process all ends and starts at the same frame before selecting a
winner. Maintain unassigned objects and membership by (camera, identity).
Update duplicate candidates only for groups that changed. Keep the winning
signature and record a stop only when it changes to a nonempty value.

Store a sorted array of starts beside immutable problem records. For Next,
use `bisect_left(starts, frame)`. For Previous, use
`bisect_right(starts, frame) - 1` and walk backward. Return at most the requested
batch. Empty results at either end are immediate. Warm lookup costs
**O(log R + K)** for R runs and K returned records, plus the size of their
object lists. There is no shape count, history replay or mask decoding on
this path.

Start with a full in-memory event sweep after an identity edit. The prototype
suggests this is cheap enough. If large captures miss the edit target, split
the timeline into blocks, recompute only blocks touched by affected tracks and
merge identical runs across block boundaries. A link can relabel whole groups.

### 4. Keep the index current

Use explicit revisions for the inputs below. Advance them with committed
changes, including undo and redo. Shape counts miss same-size rewrites and
the highest operation ID misses changes to earlier operations. Read a
consistent snapshot and publish a completed index only if its revisions
still match. For multi-step layer rewrites, mark the layer as rebuilding
until the new objects and shadow document are ready. Bound memory with a
least-recently-used cache of captures and filter variants.

| Change | Work required |
| --- | --- |
| Assign, clear, link, Outside | Update the assignment map and rebuild problem starts from cached events. Reuse all geometry. |
| Delete, restore, purge | Recompute eligibility and winners. Refresh geometry too if the layer was rewritten. |
| Zone added, changed or removed | Recheck the affected stream from that keyframe until the next zone keyframe or stream end, including masks held across the boundary. |
| Split, join, SAM edit, import, layer replacement | Refresh affected layer/stream geometry after materialization. Replace stale object IDs and shadow state. |
| Clock offset or frame map | Remap affected source intervals and rebuild starts. |
| Filter or camera settings | Select or build the matching scope from shared geometry. |
| Undo or redo | Replay the affected state in order and invalidate as for the original edit. |

Use a complete, paginated history when initializing or replaying. The current
`Host.ops_since` defaults to 5,000 operations. Share consistent folds with the
state endpoints so navigation and the viewer agree on large histories.
For ordinary appends, update cached state from new operations only.

### 5. Keep the browser fast and accurate

Retain four-result prefetch to cover network latency. Track the range that a
batch proves was searched, its direction, scope and revision. After a manual
seek outside that range, query from the new cursor. Invalidate on local or
remote zone changes, mask edits, assignments, stream changes, undo and redo.
Dropping just a deleted candidate can hide the next winner at the same frame.
Discard late responses after a change and wait for pending local writes before
accepting a new batch. Keep the existing reveal check. Never report “Nothing
left” while an index is incomplete.

## Release checks

- Compare against the reference on randomized small captures. Include zone
  changes without track boundaries, partial pixel overlap, skipped and repeated
  mapped frames, final-frame visibility, duplicate membership changes, hidden
  cameras, filters, source shadowing and SAM-only captures.
- Exercise edits during a build, two clients, undo/redo, equal-count shape
  rewrites, more than 5,000 operations, manual seeks, backward navigation at
  frame zero and no remaining problems.
- Instrument SQL and decoding calls. Warm navigation and assignment-only
  rebuilds should read zero shape payloads and decode zero masks. Confirm
  simultaneous requests share work and memory stays bounded.
- On both local captures, measure cold build time and memory, then at least
  100 warm requests near the start, middle and end in both directions.
  Proposed p95 targets are **under 10 ms** for warm server lookup and
  **under 50 ms** to refresh problem starts after a committed assignment.
  Measure click-to-highlight separately to isolate media loading and network
  delays. These are targets for the implementation.

## Implementation results

Both navigation directions now use the same sorted problem starts. Visibility
is cached by stream and reused across identity edits and display scopes. Zone
edits rebuild the affected stream's intervals and reuse containment results
for unchanged mask and zone pairs. Structural mask edits and their undo/redo
commit the operation, derived layer and shadow document in one transaction.
The browser starts prefetching when a capture opens and tracks the range and
revision each batch covers.

| Direct server call | Capture 1, with zones | Capture 2, no zones |
| --- | ---: | ---: |
| Cold build | 2,196 ms | 391 ms |
| Warm lookup, p95 | 0.0053 ms | 0.0053 ms |
| First lookup after an assignment, p95 | 3.30 ms | 4.94 ms |

These figures use 600 warm lookups and 50 assignment changes per capture.
The benchmark opened the capture data read-only and used temporary SQLite
tables for the simulated assignments and revisions. HTTP, media seek,
and rendering were outside the timings. In a separate allocation trace, the
cold builds retained 16.0 MiB and 2.3 MiB of Python allocations respectively.
Those figures cover allocations tracked by Python. SQLite's native memory is
outside that measurement. The index lives in memory and warms again after
server restart or cache eviction.

## Real session validation

Capture 4, `session_20261002_230400`, has 15,001 capture frames and six
recordings. The five XML files in `data/sam_auto/4` match the source filenames
and the imported track IDs, labels, frame numbers, outside flags, boxes and
RLE strings in SQLite. They contain 544 tracks and 91,811 keyframes. The
`cam9` recording is a composite preview and has no matching XML. The October
test copy includes the preview and the session's saved identity and mask edits.

The frame-by-frame reference matched every four-result lookup in both
directions, including the ends of the timeline. The October capture had 119
problem starts. Capture 1, the August session with saved ignore zones, had 71.
Together they covered 60,020 starting-frame and direction combinations.

| Direct server call | October, capture 4 | August, capture 1 |
| --- | ---: | ---: |
| Cold build | 142 ms | 2,195 ms |
| Warm lookup, p95 over 600 calls | 0.014 ms | 0.015 ms |
| First lookup after a committed assignment, p95 over 50 edits | 1.90 ms | 3.37 ms |

The warm and assignment-only checks issued zero queries against the shapes
table. The assignment-only checks decoded zero masks. In Chromium on localhost,
eight tested clicks took 16–76 ms to select the returned masks and start the
highlight. This timing includes client work and local requests. Video decoding
and its final paint were outside that timing. The August browser check used
cam1 media only after the seven-camera startup delayed the first navigation
request past the browser test's 15-second wait.

### Try it in the annotation tool

Open [October in Identity](http://127.0.0.1:8624/#/c/4/identity). Use the frame
field beside playback to enter a capture frame and press Enter. The table uses
the same frame numbers shown there.

| Starting frame | Action | Verified result |
| ---: | --- | --- |
| 1 | Next problem | Frame 540, unassigned `cam1` track `0`. [Screenshot](../data/next-problem-real/october-next-unassigned.png) |
| 7,499 | Next problem after a manual seek | Frame 8,105, unassigned `cam1` track `6`. |
| 15,000 | Previous problem (`Shift+P`) | Frame 14,856, unassigned `cam2` track `91`. [Screenshot](../data/next-problem-real/october-previous.png) |
| 449 | Next problem after assigning ID 23 to `cam2` tracks `1` and `3` | Frame 450, both masks highlighted. Assigning track `3` to ID 24 sends the next walk from 449 to frame 540. Undo restores the duplicate stop and redo resolves it again. [Screenshot](../data/next-problem-real/october-duplicate.png) |
| 1 on the August capture | Next problem | Frame 11, `cam1` track `1` first qualifies as it leaves the saved ignore zone. [Screenshot](../data/next-problem-real/august-ignore-zone-exit.png) |

Splitting October `cam1` track `0` at source frame 600 also passed through the
mask-edit API. Navigation selected the derived copy at frame 540, and scoping
to the Edits layer offered `0@600` at frame 600. Undo restored the imported
track as the candidate and redo selected the derived copy again.

The duplicate and split were staged on real masks in a local test database and
undone after verification. The source database, XML and recordings were used
read-only. To restart the test copy from the repository root, run
`QUORUM_CONFIG="$PWD/data/next-problem-real/config.toml" .venv/bin/python -m quorum serve`.
The [reference check](../data/next-problem-real/check.py),
[assignment timings](../data/next-problem-real/assignment-timings.py) and
[Chromium check](../data/next-problem-real/browser.py) are in the same local
directory. Run the Python checks with the repository on `PYTHONPATH` and the
Chromium check with the test server running.
