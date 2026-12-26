#!/home/jvn-server/miniconda3/envs/sam3/bin/python
"""Run SAM 3 image segmentation on every frame of each inventoried video."""
import os, sys, re, json, glob, gzip, time, hashlib, subprocess, traceback, shutil
from pathlib import Path
import cv2
import numpy as np
import torch
from PIL import Image
from pycocotools import mask as mask_utils
from sam3.model_builder import build_sam3_image_model
from sam3.model.sam3_image_processor import Sam3Processor

ROOT=Path(__file__).resolve().parent
CACHE=Path('/home/jvn-server/saba/Beeline-CCTV/.dvc/cache/files/md5')
COLLECTIONS={
 '07d74ba8d2fd3410856b58f6e2c2634b':'tracking',
 '13fb598319cecff7b33503e6e36a603c':'calibration',
 '21b7b5e5f143abd0fa92ec28222a663a':'calibration',
 '333d2c60d9ff5e7a7206d3e68336ae03':'calibration',
 'd847edc5744c887b26702e87f8578789':'archived replay',
}
CHUNK=300
HEADWEAR=ROOT.parent/'headwear_sam3_annotations'
PROMPTS=('phone','gloves')

class LowDiskSpace(Exception): pass

def check_disk():
 if shutil.disk_usage(ROOT).free < 3 * 1024**3: raise LowDiskSpace('Less than 3 GiB free; stopping before disk fills')


def inventory():
 rows=[]
 for manifest,category in COLLECTIONS.items():
  for item in json.loads((CACHE / manifest[:2] / (manifest[2:]+'.dir')).read_text()):
   m=re.search(r'(?:^|/)cam(\d+)_(\d{8}_\d{6})\.mp4$',item['relpath'])
   if m:
    rows.append(dict(session=m[2],camera=int(m[1]),category=category,source=item['relpath'],md5=item['md5'],manifest=manifest+'.dir'))
 return sorted(rows,key=lambda x:(x['session'],x['camera']))

def prepare(row):
 path=ROOT/'_work'/'current.mp4'; path.parent.mkdir(exist_ok=True)
 h=row['md5']; obj=f'/v/datasets/files/md5/{h[:2]}/{h[2:]}'
 # DVC objects on this single-disk MinIO volume use a 32-byte checksum before
 # each 1 MiB data block; all parts except the final part end on block boundaries.
 check_disk()
 print(f'Reading and verifying {row["session"]} cam{row["camera"]}',flush=True)
 proc=subprocess.Popen(['docker','run','--rm','-v','beefline-cctv_minio_data:/v:ro','alpine','sh','-c',f'for f in $(ls {obj}/*/part.* | sort -V); do cat "$f"; done'],stdout=subprocess.PIPE)
 digest=hashlib.md5()
 with path.open('wb') as out:
  while True:
   hdr=proc.stdout.read(32)
   if not hdr: break
   if len(hdr)!=32: raise RuntimeError('truncated MinIO checksum')
   data=proc.stdout.read(1048576); out.write(data); digest.update(data)
 if proc.wait()!=0 or digest.hexdigest()!=h:
  path.unlink(missing_ok=True); raise RuntimeError(f'MinIO object failed MD5 verification: {h}')
 return path

def completed(camera_dir):
 chunks=[]
 for p in camera_dir.glob('frames_*.jsonl.gz'):
  m=re.fullmatch(r'frames_(\d{9})_(\d{9})\.jsonl\.gz',p.name)
  if m: chunks.append((int(m[1]),int(m[2])))
 end=-1
 for start,stop in sorted(chunks):
  if start!=end+1 or stop<start: raise RuntimeError(f'Non-contiguous chunks in {camera_dir}')
  end=stop
 return end+1

def run_video(row,processor):
 camera_dir=ROOT/row['session']/f'cam{row["camera"]}'; camera_dir.mkdir(parents=True,exist_ok=True)
 if (camera_dir/'COMPLETE.json').exists():
  print('Already completed:',row['session'],row['camera'],flush=True); return
 start=completed(camera_dir)
 path=prepare(row)
 cap=cv2.VideoCapture(str(path))
 if not cap.isOpened(): raise RuntimeError(f'Cannot open {path}')
 fps=cap.get(cv2.CAP_PROP_FPS); total=int(cap.get(cv2.CAP_PROP_FRAME_COUNT)); width=int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)); height=int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
 if total<=0 or fps<=0: raise RuntimeError('Invalid video metadata')
 metadata={**row,'video_frames':total,'fps':fps,'width':width,'height':height,'prompts':list(PROMPTS),'prompt_inference':'separate SAM predictions sharing image features','confidence_threshold':0.5,'frame_stride':1,'mask_encoding':'COCO compressed RLE, counts ASCII; size [height,width]','coordinates':'xyxy pixel coordinates','tracking':'independent detections per frame; no cross-frame identity'}
 (camera_dir/'metadata.json').write_text(json.dumps(metadata,indent=2)+'\n')
 if start: cap.set(cv2.CAP_PROP_POS_FRAMES,start)
 print(f'{row["session"]} cam{row["camera"]}: starting frame {start}/{total}, {fps:.3f} fps',flush=True)
 index=start; begin=time.monotonic(); detections=0
 while index<total:
  check_disk()
  first=index; last=min(first+CHUNK,total)-1
  partial=camera_dir/f'.frames_{first:09d}_{last:09d}.partial'
  with gzip.open(partial,'wt',compresslevel=3,encoding='utf8') as out:
   while index<=last:
    ok,frame=cap.read()
    if not ok: raise RuntimeError(f'Cannot decode frame {index}/{total} for {row["session"]} cam{row["camera"]}')
    image=Image.fromarray(cv2.cvtColor(frame,cv2.COLOR_BGR2RGB))
    outputs={}
    with torch.autocast(device_type='cuda',dtype=torch.bfloat16):
     state=processor.set_image(image)
     for prompt in PROMPTS:
      state=processor.set_text_prompt(state=state,prompt=prompt)
      masks=state['masks'].cpu().numpy(); boxes=state['boxes'].float().cpu().numpy(); scores=state['scores'].float().cpu().numpy()
      objects=[]
      for mask,box,score in zip(masks,boxes,scores):
       rle=mask_utils.encode(np.asfortranarray(np.squeeze(mask).astype(np.uint8)))
       rle['counts']=rle['counts'].decode('ascii'); rle['size']=[int(n) for n in rle['size']]
       objects.append({'label':prompt,'score':float(score),'box_xyxy':[float(n) for n in box],'mask_rle':rle})
      outputs[prompt]=objects
    detections+=sum(len(v) for v in outputs.values())
    out.write(json.dumps({'frame':index,'time_seconds':round(index/fps,6),'objects_by_prompt':outputs},separators=(',',':'))+'\n')
    index+=1
    if (index-start)%30==0 or index==total:
     speed=(index-start)/(time.monotonic()-begin)
     print(f'{row["session"]} cam{row["camera"]}: {index}/{total} ({100*index/total:.1f}%), {speed:.2f} frames/s, phone={len(outputs['phone'])}, gloves={len(outputs['gloves'])} on last frame',flush=True)
  partial.replace(camera_dir/f'frames_{first:09d}_{last:09d}.jsonl.gz')
 cap.release(); path.unlink()
 (camera_dir/'COMPLETE.json').write_text(json.dumps({'frames':total,'completed_at':time.strftime('%Y-%m-%dT%H:%M:%S%z')},indent=2)+'\n')
 print(f'COMPLETED {row["session"]} cam{row["camera"]}',flush=True)

def session_selection(rows):
 groups={}
 for row in rows: groups.setdefault(row['session'],[]).append(row)
 selected=[]; summary={}
 for session, items in sorted(groups.items()):
  for row in items:
   d=HEADWEAR/session/f"cam{row['camera']}"
   if not (d/'COMPLETE.json').exists(): raise RuntimeError(f'Headwear annotations incomplete: {d}')
  positive=False
  for row in items:
   d=HEADWEAR/session/f"cam{row['camera']}"
   for path in sorted(d.glob('frames_*.jsonl.gz')):
    with gzip.open(path,'rt') as f:
     if any(json.loads(line)['objects'] for line in f): positive=True;break
   if positive: break
  summary[session]={'headwear_detected':positive,'cameras':len(items)}
  if positive: selected.extend(items)
  print(f"{session}: {'PROCESS' if positive else 'SKIP'} ({len(items)} cameras)",flush=True)
 (ROOT/'session_selection.json').write_text(json.dumps(summary,indent=2)+'\n')
 return selected

def main():
 rows=session_selection(inventory()); (ROOT/'inventory.json').write_text(json.dumps(rows,indent=2)+'\n')
 print(f'Selected {len(rows)} camera videos across {len(set(r["session"] for r in rows))} sessions.',flush=True)
 if '--inventory-only' in sys.argv:return
 print('Loading SAM 3 model...',flush=True)
 model=build_sam3_image_model(checkpoint_path='/home/jvn-server/Peyman/.cache/sam3/sam3.pt',load_from_HF=False,device='cuda')
 processor=Sam3Processor(model,confidence_threshold=0.5)
 failures=[]
 for i,row in enumerate(rows,1):
  print(f'\nVIDEO {i}/{len(rows)}',flush=True)
  try: run_video(row,processor)
  except LowDiskSpace:
   traceback.print_exc(); print('Stopped for low disk space; resume after freeing space.',flush=True);sys.exit(2)
  except Exception:
   traceback.print_exc();failures.append(row); print('VIDEO FAILED; continuing',flush=True)
 if failures:
  (ROOT/'failures.json').write_text(json.dumps(failures,indent=2)+'\n');print(f'Finished with {len(failures)} failed videos; rerun to retry.',flush=True);sys.exit(1)
 (ROOT/'failures.json').unlink(missing_ok=True)
 print('ALL VIDEOS COMPLETE',flush=True)
if __name__=='__main__': main()
