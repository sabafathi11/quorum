// A decoded first frame at the seek-tolerance boundary must become visible.
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import { readFileSync } from 'node:fs';

const dom = new JSDOM('<div id="media"></div><div id="overlays"></div>', { pretendToBeVisual: true });
Object.assign(globalThis, { window: dom.window, document: dom.window.document,
                          Node: dom.window.Node });
// Load the browser modules as ES modules independently of Node's package mode.
const util = 'data:text/javascript;base64,' + Buffer.from(
  readFileSync(new URL('../web/core/util.js', import.meta.url), 'utf8')).toString('base64');
const moduleUrl = (file, imports) => 'data:text/javascript;base64,' + Buffer.from(
  Object.entries(imports).reduce((source, [name, url]) => source.replace(`'${name}'`, JSON.stringify(url)),
    readFileSync(new URL(`../web/core/${file}`, import.meta.url), 'utf8'))).toString('base64');
const ui = moduleUrl('ui.js', { './util.js': util });
const { Composition } = await import(moduleUrl('media.js', { './util.js': util, './ui.js': ui }));
const capture = { id: 6, fps: 25, streams: [{ key: 'cam1',
  timestamps: [0, 0.04, 0.08], frameMap: [0, 1, 2],
  renditions: [{ id: 'grid', w: 640, h: 360 }] }],
  layout: { cells: [{ stream: 'cam1', x: 0, y: 0, w: 640, h: 360 }] } };
const app = { store: { get: key => ({ capture, frame: 0, speed: 1 })[key] },
              api: { mediaUrl: () => '/camera.mp4' }, viewport: { scale: 1, invalidate() {} } };
const composition = new Composition(app, document.getElementById('media'));
const cell = composition.cells.get('cam1');
cell.apply({ kind: 'video', id: 'grid', w: 640, t_offset: 0 }, true);
const video = cell.pending;
Object.defineProperty(video, 'readyState', { value: 2 });
assert.equal(cell.timeFor(0), 0.25 / capture.fps);
video.dispatchEvent(new window.Event('loadeddata'));
assert.equal(cell.video, video, 'decoded first-frame video remains pending');
assert.equal(video.style.opacity, '1', 'decoded first frame remains transparent');
let playing = false;
video.play = async () => { playing = true; };
video.pause = () => { playing = false; };
for (const on of [true, false, true, false]) {
  composition.play(on);
  assert.equal(playing, on);
  assert.equal(cell.video, video);
  assert.equal(cell.pending, null, 'play/pause reloaded the current rendition');
}
Object.defineProperty(video, 'paused', { get: () => !playing });
cell.promote({ id: 'full', w: 1280 });
const pending = cell.pending;
let pendingPaused = false;
pending.pause = () => { pendingPaused = true; };
let finishPlay;
video.play = () => new Promise(resolve => {
  finishPlay = () => { playing = true; resolve(); };
});
composition.play(true);
composition.play(false);
assert.equal(pendingPaused, true);
finishPlay();
await Promise.resolve();
assert.equal(playing, false, 'a late play request restarted paused video');
app.pause = () => composition.play(false);
video.play = async () => { throw new Error('Playback blocked'); };
composition.play(true);
await Promise.resolve();
await Promise.resolve();
assert.equal(composition.playing, false);
assert.match(document.getElementById('overlays').textContent, /Playback blocked/);
composition.destroy();

// A refresh of capture metadata should not replace an unchanged decoder.
let liveFrame = 0;
let liveCapture = structuredClone(capture);
const liveApp = { store: { get: key => ({ capture: liveCapture, frame: liveFrame, speed: 1 })[key] },
  api: { mediaUrl: () => '/camera.mp4' }, viewport: { scale: 1, invalidate() {} } };
const liveComp = new Composition(liveApp, document.getElementById('media'));
const liveCell = liveComp.cells.get('cam1');
liveCell.apply({ kind: 'video', id: 'grid', w: 640, t_offset: 0 }, true);
const liveVideo = liveCell.pending;
Object.defineProperty(liveVideo, 'readyState', { value: 2, configurable: true });
liveVideo.pause = () => {};
liveVideo.dispatchEvent(new window.Event('loadeddata'));
liveCapture = structuredClone(liveCapture);
liveComp.restream();
assert.equal(liveCell.video, liveVideo);
assert.equal(liveCell.pending, null, 'capture refresh unnecessarily reloaded playback');

// A mosaic that cannot present frames must not prevent a working camera from
// driving playback. The same holds when a mosaic has reached its end.
const mosaic = document.createElement('video');
Object.defineProperty(mosaic, 'readyState', { value: 0, configurable: true });
Object.defineProperty(mosaic, 'ended', { value: false, configurable: true });
liveComp.mosaic = mosaic;
assert.equal(liveComp.masterVideo().video, liveVideo, 'unready mosaic blocked the clock');
Object.defineProperty(mosaic, 'readyState', { value: 2, configurable: true });
Object.defineProperty(mosaic, 'ended', { value: true, configurable: true });
assert.equal(liveComp.masterVideo().video, liveVideo, 'ended mosaic blocked the clock');
liveComp.mosaic = null;

// If a replacement finishes loading after the playhead moves, its first seek
// must catch up before it becomes visible.
liveCell.promote({ id: 'full', w: 1280 });
const delayed = liveCell.pending;
Object.defineProperty(delayed, 'readyState', { value: 2 });
delayed.pause = () => {};
liveFrame = 2;
delayed.dispatchEvent(new window.Event('seeked'));
assert.equal(liveCell.video, liveVideo, 'stale replacement became visible');
assert.equal(delayed.currentTime, liveCell.timeFor(2, { t_offset: 0 }));
delayed.dispatchEvent(new window.Event('seeked'));
assert.equal(liveCell.video, delayed, 'caught-up replacement never became visible');

// A failed replacement must keep the working camera, including during play.
liveCell.promote({ id: 'other', w: 1920 });
const broken = liveCell.pending;
broken.pause = () => {};
liveComp.playing = true;
broken.dispatchEvent(new window.Event('error'));
assert.equal(liveCell.video, delayed);
assert.equal(liveCell.current.kind, 'video');
Object.defineProperty(delayed, 'paused', { value: false });
const slave = document.createElement('video');
Object.defineProperties(slave, { readyState: { value: 2 }, paused: { value: false },
  ended: { value: false }, duration: { value: 10 } });
slave.currentTime = 0.25;
liveComp.cells.set('slave', { video: slave, spec: { w: 1, h: 1 },
  timeFor: () => 0.05, destroy() {} });
delayed.dispatchEvent(new window.Event('waiting'));
assert.equal(liveComp.masterVideo().video, slave, 'buffering master froze a working camera');
delayed.dispatchEvent(new window.Event('playing'));
assert.equal(liveComp.masterVideo().video, delayed, 'recovered master did not resume');
liveComp.syncSlaves(2);
assert.equal(slave.currentTime, 0.05, 'a large camera drift was left to recover slowly');
liveComp.destroy();

// A camera without a playable rendition must not leave a frozen still behind
// while another camera drives the masks forward.
const stillCapture = { id: 7, fps: 25, streams: [{ key: 'cam1', renditions: [] }],
  layout: { cells: [{ stream: 'cam1', x: 0, y: 0, w: 640, h: 360 }] } };
let stillFrame = 0;
const stillApp = { store: { get: key => ({ capture: stillCapture, frame: stillFrame, speed: 1 })[key] },
  api: { token: '' }, viewport: { scale: 1, invalidate() {} } };
const stillComp = new Composition(stillApp, document.getElementById('media'));
const stillCell = stillComp.cells.get('cam1');
stillCell.apply({ kind: 'still', id: 'still' }, true);
const oldImage = stillCell.el.querySelector('img');
assert.ok(oldImage, 'initial still was not requested');
oldImage.dispatchEvent(new window.Event('load'));
assert.equal(oldImage.style.opacity, '1');
stillFrame = 1;
stillCell.refreshStill();
assert.equal(oldImage.style.opacity, '0', 'old video frame remained visible after a seek');
assert.ok(stillCell.stillTimer, 'throttled frame was never scheduled for retry');
stillComp.playing = true;
assert.equal(stillCell.choose(640, true), null, 'unprepared camera shows a frozen still during playback');
stillComp.destroy();
dom.window.close();
console.log('First frame at the seek boundary is visible.');
