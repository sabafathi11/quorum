# SAM 3.1 tracker LoRA finetune

Goal: fewer ID breaks for people within one camera. The plan and the data rules
are in [PLAN.md](PLAN.md).

All commands run from this folder:

```sh
cd /home/jvn-server/saba/quorum/finetune_sam
alias py='/home/jvn-server/miniconda3/envs/sam3/bin/python -B'
nvidia-smi        # the GPU is shared; training needs about 12 GB free
```

## 1. Frames (once, about 36 GB under `cache/`)

```sh
py prepare.py     # safe to rerun; only extracts what is missing
```

`cache/labels.pkl` holds the parsed labels. Delete it if the XML files change.

## 2. Baseline (no training)

```sh
py bridge_eval.py --split val     # runs/bridge_val_baseline.json
py bridge_eval.py --split test    # runs/bridge_test_baseline.json
py eval_pipeline.py --from-labels # ID switches and IDF1 of the current SAM tracks
```

If the tracker alone already bridges more than about 70% of the breaks of 10 s or
less, the fault is mostly in how the pipeline links tracks, not in the tracker.

## 3. Train

```sh
py train.py --name check --overfit 4 --steps 40 --val-every 10   # does it learn at all
py train.py --name r8                                            # the full run
py train.py --name r8 --resume                                   # after an interruption
```

The full run is 1,500 updates of 4 clips. It is scored every 250 updates on 60
validation clips and 150 validation breaks, keeps the best weights in
`runs/r8/best.pt`, and stops early after 3 scorings without a better bridging
rate. Progress is in `runs/r8/log.jsonl`; step 0 there is the untouched model.

A long run should survive a closed terminal:

```sh
nohup /home/jvn-server/miniconda3/envs/sam3/bin/python -B train.py --name r8 > r8.out 2>&1 &
```

## 4. Test, once, after all choices are made

```sh
py bridge_eval.py --split test --lora runs/r8/best.pt
py export.py runs/r8/best.pt ../data/models/checkpoints/sam3.1_multiplex_people_r8.safetensors
```

For the whole pipeline: run the annotator on the six 20260617 videos with the new
checkpoint, put the XML files (named with `cam1` ... `cam6`) in one folder, and
compare with a run on the old checkpoint:

```sh
py eval_pipeline.py --pred /path/to/xml_folder
```

## 5. Deploy

The 3090 host launcher looks for
`runs/r8/sam3.1_multiplex_people_r8.safetensors` under `finetune_sam/`. Set
`SAM_PEOPLE_R8_CKPT` on the SAM service to use a different path. For Docker
Compose, place the checkpoint under the mounted `DATA` directory and set
`SAM_PEOPLE_R8_CKPT` to its absolute path.

In Quorum's **SAM** workspace, **SAM model** switches between Original SAM 3.1
and Fine-tuned SAM 3.1 (People R8). The selection applies to previews, mask
propagation, and auto-annotation. The original is the default. Auto-annotation
stores People R8 XML in `data/sam_auto/<capture_id>/people_r8/`.

## Files

| File | What it does |
|---|---|
| `common.py` | paths, session split, label parsing, ignore zones, break finding |
| `prepare.py` | extracts the 5 fps frames |
| `model.py` | loads the tracker, adds LoRA, runs it over a clip |
| `data.py` | training and validation clips |
| `loss.py` | mask, IoU and object-score losses with the ignore rules |
| `train.py` | training loop |
| `bridge_eval.py` | can the tracker carry a person across a break |
| `eval_pipeline.py` | detection, segmentation and tracking metrics (HOTA, IDF1, ID switches, IoU, Dice, ...) |
| `export.py` | merges the LoRA into a runtime checkpoint |
| `build_zones.py`, `zone_painter.py` | make the ignore zones |
| `third_party/sam_source` | the SAM 3 code copied from the runtime image |

`third_party/`, `cache/`, `runs/` and all images are not in git. On a new clone,
copy `/src/sam_source` out of the `r8.im/fardinayar/quorum-sam` image into
`third_party/sam_source`.
