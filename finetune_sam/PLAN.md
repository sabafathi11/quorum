# SAM 3.1 LoRA finetune: training plan

Status: implemented; commands are in README.md. Written 2026-12-25.

## Goal

Fewer ID breaks for people **within one camera**, by finetuning the SAM 3.1
multiplex tracker with LoRA. Matching people across cameras is out of scope.

## Data

Root: `/media/jvn-server/185A27335A270CD61/beefline`.
Labels: `annotations/human/fixed-id/<session>/cam*_<session>_consistent.xml`
(load only these; the folder also holds duplicate variants).

| Split | Sessions | Camera videos |
|---|---|---|
| Train | 20260604, 20260605, 20260609, 20260612, 20260811 | 31 |
| Validation | last 20% (by time) of each training video | same 31 |
| Test | 20260617_164534, not used for any decision during training | 6 |

- `consistent_id` 200 (outside) and missing IDs mark **ignored people** (rule below).
- Video frame = annotation frame / `round(xml_size / video_frame_count)`.
- Frames are 1920x1080, except August cam7 at 2592x1904.
- Mask outlines are SAM 3 output. The human information is which tracks are the
  same person.

## Where IDs break today

A "break" is one person's ID continuing on a different SAM track in the same camera.

| Time the person has no mask | Train | Test |
|---|---|---|
| none (0.2 s or less) | 234 (9%) | 44 (7%) |
| up to 2 s | 837 (32%) | 191 (30%) |
| 2 to 10 s | 911 (35%) | 243 (38%) |
| 10 to 60 s | 496 (19%) | 120 (19%) |
| over 60 s | 150 (6%) | 43 (7%) |
| Total | 2,628 | 641 |

Target: breaks of 10 s or less (75% of training breaks). Longer ones usually need
re-identification. Track start times show no regular period, so chunk stitching
does not look like the main cause.

## Phase 0: baseline and go/no-go (no training)

1. **Bridging test.** For each break, start the tracker alone from a mask before
   the break, run it across, and check for IoU >= 0.5 with the labelled mask
   after it. Report by gap length.
2. **Full pipeline on test.** Run the current annotator on 20260617 and record
   IDF1 and ID switches per camera (`eval_pipeline.py`). The SAM tracks the labels
   were fixed from give 641 switches and IDF1 48.0% on this session.
3. **Cheap fixes.** Try the detector-to-tracker association settings and
   `max_obj_ptrs` on validation.

Decision (proposed threshold): if the tracker alone already bridges more than
about 70% of breaks of 10 s or less, the fault is in the pipeline's association
logic. Fix that and do not train.

## Phase 1: data loader

- Clips of 8 frames with a random stride of 1 to 5 (up to about 7 s at 5 fps).
- About 70% of clips contain a break of 10 s or less; 30% are random, so normal
  tracking is not forgotten.
- Up to 8 people per clip (fit to GPU memory).
- **Any frame with no mask for a person is ignored for that person**, in both the
  mask loss and the "is present" loss. This covers gaps, and also the frames
  before and after their labelled track (they may have walked out and been marked
  `200`, or SAM may have lost them). A missing label never means "absent". The
  cost: training gets no examples of a person leaving, so check on validation for
  masks that linger after someone has gone.
- Augmentation: flip, colour jitter, small scale and crop, same across a clip.

### Ignored people (`200` or no ID)

The model must not be punished for finding them.

- Never used as a prompt, a training target or a link between tracks, and never
  counted as absent.
- **Evaluation:** a detection matching an ignored person (IoU > 0.5) is dropped,
  not counted as a false positive. Same for baseline and finetuned.
- **Detector finetuning, if it happens:** treat them as ignore regions in the
  matching loss, never as background.
- One deliberate exception: if a tracked person's mask spreads or jumps onto an
  ignored person, those pixels still count in the loss, because that is a real
  tracking error. Inside an ignore zone they do not count.
- They are 122,765 masks, and only 2 overlap (IoU > 0.5) a person with an ID.

- Every `200` mask also touches an ignore zone (see below). Masks with no ID are
  covered by this rule, not necessarily by a zone.

### Ignore zones

| Sessions | File (copy in `annotations/ignore_zones/`) | Cameras with zones |
|---|---|---|
| August (20260811) | `finetune_sam/ignore_zones_august.json` | cam1, 2, 3, 4, 6, 7 |
| June (all five, including test) | `finetune_sam/ignore_zones_june.json` | cam1, 2, 4 |

Both are `quorum.ignore-zones/v1`, in source pixels. `build_zones.py` makes them
from the painted zones (`ignore_zones_june_painted.json`, and the Beeline-CCTV
file for August, left unchanged) by growing into pixels where a `200` person was
and no staff mask ever was, plus small patches. All 103,240 `200` masks touch a
zone. Staff masks touching a zone went from 3.3% to 3.6% (June) and 6.7% to 12.6%
(August). Those staff stay supervised. These grown zones are for training and
testing only, not for the live camera pipeline.

- **Mask loss:** skip pixels that are inside a zone and outside the labelled mask
  (`valid = not (zone and not gt)`). Extra mask there costs nothing, and a person
  partly inside a zone is still supervised. Apply `valid` to focal and dice
  (prediction and target) and to the IoU target.
- **Whole people and detections:** any person or detection with even one pixel
  inside a zone is ignored, **unless it is a labelled person with an ID**. Staff
  stay supervised.
- The zone mask gets the same flip, scale and crop as the frames.
- **Evaluation:** drop detections that touch a zone and match no labelled person
  with an ID, for the baseline and the finetuned model alike. This is stricter than
  the app's own rule (entirely inside), which is left unchanged.
- 22 June staff masks fall entirely inside a zone, which is negligible.
- With the detector frozen, training never penalizes finding a new person in a
  zone. If the detector is finetuned later, its matching loss must skip
  predictions that touch a zone and match no staff member.

## Phase 2: training

Training and evaluation share one rollout (`model.py`): prompt with masks on the
first frame, then call the tracker's `track_step` once per frame. The SAM 3 code's
own training path (correction clicks, adding and removing objects) is not used.

| Part | Parameters in checkpoint | Treatment |
|---|---|---|
| Image backbone | 820M | frozen, run without gradients |
| Memory attention (`tracker.model.transformer`) | 6.8M | LoRA |
| Memory encoder (`maskmem_backbone`) | 3.9M | frozen at first |
| Mask decoder (`sam_mask_decoder`) | 4.1M | frozen at first; LoRA in a second run |
| Detector heads and transformer | about 33M | frozen |

- LoRA rank 8 (compare 16), on all 48 linear layers of the memory attention
  (311k trainable values).
- Loss: focal 20, dice 1, IoU 1, object score 1 (SAM 2 defaults).
- AdamW, learning rate 1e-4 on LoRA weights, cosine decay, bf16, batch of one
  clip with 4-clip gradient accumulation; 1,500 updates (6,000 clips).
- Features are computed on the fly. Caching all of them would need far more disk
  than is free.
- Code and SAM 3 version must match the runtime container, so the weights load
  the same way.

A training step peaks at about 11.5 GB with 8 frames and 8 people.

Order: (a) one forward and backward pass, to measure memory and speed; (b) overfit
a few clips; (c) full run with validation every 250 updates, stopping when the
validation bridging rate stops improving.

## Phase 3: test and deploy

- Run once on 20260617: bridging rate by gap length, IDF1, ID switches, and
  mask IoU on ordinary frames.
- Accept only if ID metrics improve and ordinary-frame IoU does not drop.
- Merge LoRA into the base weights, save a new `.safetensors` with the same keys,
  and point the service at it with `SAM_CKPT`. The old file stays for rollback.

## Limits of the result

- Test labels start from SAM's own masks, so people SAM never detected are not
  counted, and the baseline is flattered.
- The same staff probably appear in train and test. The score says little about a
  new site.
- The GPU is shared. Check it is free enough before each run.

## Code layout (all under `finetune_sam/`)

`common.py`, `prepare.py`, `model.py`, `data.py`, `loss.py`, `train.py`,
`bridge_eval.py`, `eval_pipeline.py`, `export.py`
