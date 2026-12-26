#!/bin/bash
# Every long run, one after another. Safe to start again: finished steps are skipped
# and training continues from its last save.
#   setsid nohup bash queue.sh >> runs/queue/queue.log 2>&1 < /dev/null &
cd "$(dirname "$0")" || exit 1
PY="/home/jvn-server/miniconda3/envs/sam3/bin/python -B"
RUN=runs/r8
mkdir -p runs/queue

log() { echo "$(date '+%F %T') $*"; }

free_mib() { nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits | head -1; }

wait_gpu() {   # MiB needed; the GPU is shared, so wait for room
    local told=0
    while [ "$(free_mib)" -lt "$1" ]; do
        [ $told = 0 ] && log "waiting for $1 MiB of free GPU memory" && told=1
        sleep 60
    done
}

step() {       # name, MiB of GPU needed, command...
    local name=$1 need=$2 try
    shift 2
    if [ -f "runs/queue/$name.done" ]; then log "$name: already done"; return 0; fi
    for try in $(seq 1 20); do
        wait_gpu "$need"
        log "$name: start (try $try)"
        if "$@" >> "runs/queue/$name.log" 2>&1; then
            touch "runs/queue/$name.done"
            log "$name: finished"
            $PY report.py > runs/queue/REPORT.txt 2>&1
            return 0
        fi
        log "$name: failed, see runs/queue/$name.log"
        sleep 300
    done
    return 1
}

train() {
    if [ -f $RUN/last.pt ]; then $PY train.py --name r8 --resume; else $PY train.py --name r8; fi
}

step baseline_val  7000 $PY bridge_eval.py --split val
step baseline_test 7000 $PY bridge_eval.py --split test
if step train 12500 train; then
    step finetuned_val  7000 $PY bridge_eval.py --split val --lora $RUN/best.pt
    step finetuned_test 7000 $PY bridge_eval.py --split test --lora $RUN/best.pt
    step export 0 $PY export.py $RUN/best.pt $RUN/sam3.1_multiplex_people_r8.safetensors
fi
$PY report.py > runs/queue/REPORT.txt 2>&1
log "queue finished; results in runs/queue/REPORT.txt"
