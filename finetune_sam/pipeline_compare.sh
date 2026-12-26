#!/bin/bash
# The full annotator on the test cameras, old and finetuned checkpoint, one camera
# at a time. The videos are 5 fps already, hence --frame_stride 1 (the original
# 25 fps runs used 5). Safe to start again: finished XML files are skipped.
#   setsid nohup bash pipeline_compare.sh >> runs/pipeline/queue.log 2>&1 < /dev/null &
cd "$(dirname "$0")" || exit 1
HERE=$PWD
DRIVE=/media/jvn-server/185A27335A270CD61
SESSION=20260617_164534
IMAGE=r8.im/fardinayar/quorum-sam
PY="/home/jvn-server/miniconda3/envs/sam3/bin/python -B"
OUT=runs/pipeline
OLD=$HERE/../data/models/checkpoints/sam3.1_multiplex_fp16.safetensors
NEW=$HERE/runs/r8/sam3.1_multiplex_people_r8.safetensors
mkdir -p $OUT/old $OUT/r8

log() { echo "$(date '+%F %T') $*"; }

run() {   # model name, checkpoint, camera
    local name=$1 ckpt=$2 cam=$3 try
    local xml=$OUT/$name/${cam}_${SESSION}.xml
    [ -f "$xml" ] && { log "$name $cam: already done"; return 0; }
    for try in 1 2 3 4 5 6; do
        while [ "$(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits | head -1)" -lt 17500 ]; do sleep 60; done
        log "$name $cam: start (try $try)"
        # the annotator has its checkpoint path built in, so mount ours over it
        if docker run --rm --gpus all --name sam-compare \
            -e PYTHONPATH=/src/sam_source -e PYTHONUNBUFFERED=1 \
            -e PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True \
            -v "$HERE/../plugins/sam/annotator":/annotator:ro \
            -v "$ckpt":/opt/nuclio/sam/sam3.1_multiplex_fp16.safetensors:ro \
            -v $DRIVE:$DRIVE:ro -v "$HERE/$OUT":/out \
            --entrypoint python3 $IMAGE /annotator/main.py \
            --video $DRIVE/beefline/videos/$SESSION/${cam}_${SESSION}.mp4 \
            --text_prompt person --label_name person \
            --max_num_objects 20 --chunk_frames 64 --overlap_frames 4 --frame_stride 1 \
            --max_resolution 720 --fill_hole_area 64 \
            --output /out/$name/${cam}_${SESSION}.partial \
            > $OUT/$name/${cam}.log 2>&1; then
            mv $OUT/$name/${cam}_${SESSION}.partial "$xml"
            log "$name $cam: finished"
            return 0
        fi
        log "$name $cam: failed, see $OUT/$name/${cam}.log"
        sleep 300
    done
    return 1
}

done_cams=()
for cam in cam1 cam2 cam3 cam4 cam5 cam6; do
    run old "$OLD" $cam && run r8 "$NEW" $cam || continue
    done_cams+=($cam)
    for name in old r8; do
        echo "== $name"; $PY eval_pipeline.py --pred $OUT/$name --cam "${done_cams[@]}"
    done > $OUT/REPORT.txt 2>&1
    log "$cam compared; see $OUT/REPORT.txt"
done
log "queue finished"
