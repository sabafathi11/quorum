# SAM 3 phone and gloves annotations

Each frame is encoded once and SAM 3 receives two separate predictions: the exact prompts `phone` and `gloves`. The results for each prompt are saved separately under `objects_by_prompt.phone` and `objects_by_prompt.gloves` in each JSONL frame record. No combined text prompt is used. The confidence threshold is 0.5 and detections are independent across frames (no tracking IDs).

A session is included only if at least one of its cameras had a saved headwear detection at the threshold in the completed headwear batch. All cameras of included sessions are processed. `session_selection.json` records which were included and excluded. No inference is run on excluded sessions.

Results are in `SESSION/camN/`, in compressed `frames_START_END.jsonl.gz` chunks. Boxes are pixel `xyxy`; masks are COCO compressed RLE with ASCII counts. Each completed camera has a `COMPLETE.json` file. Complete chunks are reused on restart. `batch.log` records progress. One source video at a time is recovered from MinIO into `_work` and verified against its DVC hash; the MinIO volume is read-only. The job stops if free disk space falls under 3 GiB.
