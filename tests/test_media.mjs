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
dom.window.close();
console.log('First frame at the seek boundary is visible.');
