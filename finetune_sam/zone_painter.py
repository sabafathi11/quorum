#!/usr/bin/env python3
"""Paint the June ignore zones on one frame per camera.

    .venv/bin/python finetune_sam/zone_painter.py      then open http://127.0.0.1:8790

The June cameras did not move between sessions, so one set of zones covers all
five. Save writes finetune_sam/ignore_zones_june_painted.json; then run build_zones.py.
"""
import argparse, base64, json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
VIDEOS = Path('/media/jvn-server/185A27335A270CD61/beefline/videos')
AUGUST = Path('/home/jvn-server/saba/Beeline-CCTV/ML/pipeline/config/ignore_zones.json')
SESSION = '20260617_164534'
JUNE = ['20260604_045509', '20260605_174327', '20260609_010557', '20260612_212745', SESSION]
CAMS = [f'cam{i}' for i in range(1, 7)]
W, H = 1920, 1080


def data_url(ext, img, *params):
    ok, buf = cv2.imencode(ext, img, list(params))
    assert ok
    return f"data:image/{ext[1:].replace('jpg', 'jpeg')};base64,{base64.b64encode(buf).decode()}"


def decode(keyframe):
    x, y, w, h = keyframe['box']
    flat = np.zeros(w * h, np.uint8)
    pos = 0
    for i, n in enumerate(int(v) for v in keyframe['rle'].split(',')):
        if i % 2:
            flat[pos:pos + n] = 1
        pos += n
    mask = np.zeros((H, W), np.uint8)
    mask[y:y + h, x:x + w] = flat.reshape(h, w)
    return mask


def encode(mask):
    ys, xs = np.nonzero(mask)
    x, y = int(xs.min()), int(ys.min())
    w, h = int(xs.max()) - x + 1, int(ys.max()) - y + 1
    flat = mask[y:y + h, x:x + w].reshape(-1)
    edges = np.flatnonzero(flat[1:] != flat[:-1]) + 1
    runs = np.diff(np.concatenate(([0], edges, [flat.size]))).tolist()
    if flat[0]:
        runs.insert(0, 0)  # runs always start with background
    return {'frame': 0, 'box': [x, y, w, h], 'rle': ','.join(map(str, runs))}


def zones_in(path):
    if not path.exists():
        return {}
    streams = json.loads(path.read_text())['streams']
    return {c: decode(s['keyframes'][0]) for c, s in streams.items() if s['keyframes']}


def overlay(mask):
    rgba = np.zeros((H, W, 4), np.uint8)
    rgba[mask > 0] = (0, 0, 255, 255)
    return data_url('.png', rgba)


def state(out):
    saved, august = zones_in(out), zones_in(AUGUST)
    # Only cam1 still lines up with August, so it is the only one pre-filled.
    start = saved if out.exists() else {c: m for c, m in august.items() if c == 'cam1'}
    cams = {}
    for c in CAMS:
        ok, img = cv2.VideoCapture(str(VIDEOS / SESSION / f'{c}_{SESSION}.mp4')).read()
        if not ok:
            raise SystemExit(f'cannot read the first frame of {c}')
        cams[c] = {'frame': data_url('.jpg', cv2.resize(img, (W, H)), cv2.IMWRITE_JPEG_QUALITY, 90),
                   'mask': overlay(start[c]) if c in start else None,
                   'august': overlay(august[c]) if c in august else None}
    return {'session': SESSION, 'cams': cams}


def save(out, pngs):
    streams = {}
    for cam in CAMS:
        keyframes = []
        if pngs.get(cam):
            raw = base64.b64decode(pngs[cam].split(',', 1)[1])
            rgba = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
            mask = (rgba[:, :, 3] > 127).astype(np.uint8)
            if mask.shape == (H, W) and mask.any():
                keyframes = [encode(mask)]
        streams[cam] = {'width': W, 'height': H, 'keyframes': keyframes}
    out.write_text(json.dumps({
        'format': 'quorum.ignore-zones/v1', 'coordinate_space': 'source_pixels',
        'capture': {'key': 'june_2026', 'name': 'June sessions'}, 'sessions': JUNE,
        'semantics': {'ignored_detection': 'all foreground pixels are inside the zone',
                      'timeline': 'a keyframe holds until the next keyframe in that stream'},
        'streams': streams}, indent=1))
    return [c for c, s in streams.items() if s['keyframes']]


PAGE = r"""<!doctype html><meta charset="utf-8"><title>June ignore zones</title>
<style>
 body{margin:0;background:#151515;color:#eee;font:14px system-ui}
 #bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px}
 button{background:#333;color:#eee;border:1px solid #555;border-radius:4px;padding:6px 12px;cursor:pointer}
 button.on{background:#c0392b;border-color:#e74c3c}
 #save{background:#1e7e45}
 canvas{display:block;margin:auto;max-width:100vw;max-height:calc(100vh - 100px);cursor:crosshair;touch-action:none}
 #msg{padding:0 8px;color:#9c9}
</style>
<div id="bar"><span id="cams"></span><span>|</span>
 <button data-tool="brush" class="on">Brush (B)</button>
 <button data-tool="erase">Eraser (E)</button>
 <button data-tool="poly">Polygon (P)</button>
 <label>size <input id="size" type="range" min="5" max="200" value="50"></label>
 <button id="undo">Undo (Ctrl+Z)</button><button id="clear">Clear camera</button>
 <label><input id="ref" type="checkbox"> show August zone</label>
 <button id="save">Save (Ctrl+S)</button></div>
<div id="msg">Loading frames...</div>
<canvas id="view" width="1920" height="1080"></canvas>
<script>
const $ = s => document.querySelector(s), view = $('#view'), g = view.getContext('2d');
const RED = '#ff0000', cams = {};
let cur = 'cam2', tool = 'brush', drawing = false, last = null, mouse = null, poly = [], dirty = false;
const load = src => new Promise(ok => { if (!src) return ok(null); const i = new Image(); i.onload = () => ok(i); i.src = src; });
const mk = () => Object.assign(document.createElement('canvas'), {width: 1920, height: 1080});

fetch('state').then(r => r.json()).then(async s => {
  for (const [name, c] of Object.entries(s.cams)) {
    const mask = mk(), img = await load(c.mask);
    if (img) mask.getContext('2d').drawImage(img, 0, 0);
    cams[name] = {frame: await load(c.frame), august: await load(c.august), mask, undo: []};
    const b = document.createElement('button');
    b.textContent = name + (name === 'cam2' || name === 'cam6' ? ' *' : '');
    b.dataset.cam = name; b.onclick = () => pick(name);
    $('#cams').append(b, ' ');
  }
  $('#msg').textContent = 'Frame from ' + s.session + '. Paint what should be ignored. * = needs a new zone.';
  pick(cur);
});

function pick(name) {
  cur = name; poly = []; drawing = false;
  document.querySelectorAll('[data-cam]').forEach(b => b.classList.toggle('on', b.dataset.cam === name));
  draw();
}
function setTool(t) {
  tool = t; poly = [];
  document.querySelectorAll('[data-tool]').forEach(b => b.classList.toggle('on', b.dataset.tool === t));
  if (t === 'poly') $('#msg').textContent = 'Click the corners, then press Enter or double-click to fill. Esc cancels.';
  draw();
}
function draw() {
  const c = cams[cur]; if (!c) return;
  g.globalAlpha = 1; g.drawImage(c.frame, 0, 0);
  if ($('#ref').checked && c.august) { g.globalAlpha = .35; g.filter = 'hue-rotate(200deg)'; g.drawImage(c.august, 0, 0); g.filter = 'none'; }
  g.globalAlpha = .45; g.drawImage(c.mask, 0, 0); g.globalAlpha = 1;
  g.strokeStyle = '#fff'; g.lineWidth = 2;
  if (poly.length) { g.beginPath(); poly.forEach((p, i) => i ? g.lineTo(...p) : g.moveTo(...p)); if (mouse) g.lineTo(...mouse); g.stroke(); }
  if (mouse && tool !== 'poly') { g.beginPath(); g.arc(mouse[0], mouse[1], $('#size').value / 2, 0, 7); g.stroke(); }
}
const pos = e => { const r = view.getBoundingClientRect(); return [(e.clientX - r.left) * 1920 / r.width, (e.clientY - r.top) * 1080 / r.height]; };
function snapshot() {
  const c = cams[cur];
  c.undo.push(c.mask.getContext('2d').getImageData(0, 0, 1920, 1080));
  if (c.undo.length > 25) c.undo.shift();
  dirty = true;
}
function stroke(a, b) {
  const m = cams[cur].mask.getContext('2d');
  m.globalCompositeOperation = tool === 'erase' ? 'destination-out' : 'source-over';
  m.strokeStyle = RED; m.lineCap = m.lineJoin = 'round'; m.lineWidth = $('#size').value;
  m.beginPath(); m.moveTo(...a); m.lineTo(b[0] + .01, b[1]); m.stroke();
}
function fill() {
  if (poly.length >= 3) {
    snapshot();
    const m = cams[cur].mask.getContext('2d');
    m.globalCompositeOperation = 'source-over'; m.fillStyle = RED;
    m.beginPath(); poly.forEach((p, i) => i ? m.lineTo(...p) : m.moveTo(...p)); m.fill();
  }
  poly = []; draw();
}
function undo() { const c = cams[cur], d = c.undo.pop(); if (d) { c.mask.getContext('2d').putImageData(d, 0, 0); draw(); } }
async function save() {
  const out = {};
  for (const [n, c] of Object.entries(cams)) out[n] = c.mask.toDataURL('image/png');
  const r = await fetch('save', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(out)});
  const t = await r.json();
  if (r.ok) dirty = false;
  $('#msg').textContent = r.ok ? 'Saved ' + t.file + ' with zones on: ' + (t.cams.join(', ') || 'none') : 'Save FAILED: ' + t.error;
}

view.onpointerdown = e => {
  if (e.button) return;
  if (tool === 'poly') { poly.push(pos(e)); return draw(); }
  view.setPointerCapture(e.pointerId); snapshot(); drawing = true; last = pos(e); stroke(last, last); draw();
};
view.onpointermove = e => { mouse = pos(e); if (drawing) { stroke(last, mouse); last = mouse; } draw(); };
view.onpointerup = view.onpointercancel = () => drawing = false;
view.onpointerleave = () => { mouse = null; draw(); };
view.ondblclick = () => { if (tool === 'poly') fill(); };
document.querySelectorAll('[data-tool]').forEach(b => b.onclick = () => setTool(b.dataset.tool));
$('#undo').onclick = undo; $('#save').onclick = save; $('#ref').onchange = draw; $('#size').oninput = draw;
$('#clear').onclick = () => { snapshot(); cams[cur].mask.getContext('2d').clearRect(0, 0, 1920, 1080); draw(); };
onkeydown = e => {
  const k = e.key.toLowerCase();
  if (e.ctrlKey || e.metaKey) { if (k === 's') { e.preventDefault(); save(); } if (k === 'z') { e.preventDefault(); undo(); } return; }
  if (k === 'b') setTool('brush'); if (k === 'e') setTool('erase'); if (k === 'p') setTool('poly');
  if (k === 'enter') { e.preventDefault(); fill(); }
  if (k === 'escape') { poly = []; draw(); }
};
onbeforeunload = e => { if (dirty) e.preventDefault(); };
</script>
"""


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, kind='application/json'):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/':
            self.reply(200, PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/state':
            self.reply(200, state(self.server.out))
        else:
            self.reply(404, {'error': 'not found'})

    def do_POST(self):
        # JSON only, so another web page cannot post here without a preflight.
        if self.path != '/save' or self.headers.get('Content-Type') != 'application/json':
            return self.reply(404, {'error': 'not found'})
        try:
            pngs = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            self.reply(200, {'cams': save(self.server.out, pngs), 'file': str(self.server.out)})
        except Exception as e:
            self.reply(500, {'error': repr(e)})

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=8790)
    ap.add_argument('--out', type=Path, default=HERE / 'ignore_zones_june_painted.json')
    args = ap.parse_args()
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    server.out = args.out
    print(f'http://127.0.0.1:{args.port}  ->  {args.out}', flush=True)
    server.serve_forever()
