# SAM 3 headwear annotations

The job processes every decodable frame (stride 1) of the 56 camera videos in the listed DVC manifests. It runs the SAM 3 image model independently on each frame with prompt `headwear` and confidence threshold 0.5. Objects do not have identities across frames.

Results are organized as `SESSION/camN/`. `metadata.json` records the source and video metadata; each `frames_START_END.jsonl.gz` holds one JSON object per frame, with zero-based frame number, timestamp, and a list of detections. Each detection has a score, an `xyxy` pixel bounding box, and a COCO compressed RLE mask (`size` is `[height, width]`, `counts` is ASCII). Empty lists indicate no detections above threshold. `COMPLETE.json` is written only when that camera finishes. Partial chunks are not completed annotations.

The job verifies each recovered MinIO object against its DVC MD5 and holds only one video locally at a time. Completed chunks are reused on restart; the current chunk is redone. `inventory.json` lists the source objects. Check the terminal and `batch.log` for progress or errors. A `failures.json` file is written if any video fails. The source volume is mounted read-only.
