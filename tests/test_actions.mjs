// Exercise the actual Actions UI, including the source/capture time mapping.
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import plugin from '../plugins/actions/web/actions.js';
import { Store } from '../web/core/store.js';
import { h } from '../web/core/util.js';
import * as ui from '../web/core/ui.js';

const dom = new JSDOM('<div id="overlays"></div><div id="inspector"></div>', { url: 'http://localhost' });
for (const k of ['window', 'document', 'Node', 'Event']) globalThis[k] = dom.window[k];
const object = { id: 9, stream: 'cam1', key: 'worker', first_frame: 0, last_frame: 99 };
const store = new Store({ capture: { id: 1, fps: 10, n_frames: 200,
  streams: [{ key: 'cam1', n_frames: 100, width: 100, height: 100 }], layout: { cells: [{ stream: 'cam1', x: 0, y: 0, w: 100, h: 100 }] } },
  selection: new Set([9]), frame: 20, tool: 'actions', playing: false, jobs: [] });
const events = new Map(), commands = [], calls = [], jobs = [], completions = [];
const annotations = [];
const scores = { using_phone: .55, cleaning_table: .2, mopping: .1, cleaning_floor: .08, other: .07 };
const prompts = Object.fromEntries(Object.keys(scores).map(k => [k, [k]]));
let serverSettings = { url: 'http://model:32951', prompts: structuredClone(prompts), version: 0 }, settingsConflict = false;
let inspector, saveError = false, videoPlaying = false, releaseSave = null, entriesCalls = 0;
const app = {
  primaryData: () => ({ mapFrame: (s, f) => Math.floor(f / 2), unmapFrame: (s, f) => f * 2 }),
  renderInspector: () => { if (inspector) document.getElementById('inspector').replaceChildren(inspector()); },
  watchJob: (job, done) => completions.push(done),
  setFrame: frame => store.set({ frame }),
  playOn: () => { store.set({ playing: true }); videoPlaying = true; },
  pause: () => { store.set({ playing: false }); videoPlaying = false; },
};
window.quorum = app;
const ctx = {
  h, store, ui: { ...ui, toast: () => {} }, manifest: { provides: { jobs: [{ kind: 'auto', params: {} }] } },
  api: { cancelJob: async () => {}, exportUrl: path => '/download/' + path },
  objectOf: () => object, findObject: () => object, entriesAt: () => { entriesCalls++; return [{ object, payload: { box: [10, 20, 30, 40] } }]; },
  reveal: async (ids, opts) => { store.set({ selection: new Set(ids), frame: opts.frame }); return { shown: ids }; },
  toast() {}, invalidate() {}, keyColor: () => 'green', undo: async () => {},
  on: (name, fn) => { events.set(name, fn); }, onOp: fn => events.set('op', fn),
  emit() {}, registerCommand: c => commands.push(c), registerLaneDecorator() {},
  registerInspector: (id, fn) => { assert.equal(id, 'actions'); inspector = fn; },
  call: async (path, opts = {}) => {
    calls.push({ path, ...opts });
    if (path.endsWith('/state')) return { annotations: [...annotations], settings: structuredClone(serverSettings) };
    if (opts.method === 'PUT' && path.endsWith('/settings')) {
      if (settingsConflict) { settingsConflict = false; serverSettings.version++; serverSettings.prompts.external_action = ['Someone is moving.']; throw Object.assign(new Error('stale settings'), { status: 409 }); }
      assert.equal(opts.body.version, serverSettings.version);
      serverSettings = { ...structuredClone(opts.body), version: serverSettings.version + 1 };
      return structuredClone(serverSettings);
    }
    if (path.endsWith('/status')) return { ok: true };
    if (opts.method === 'POST' && path.endsWith('/annotations')) {
      if (saveError) throw new Error('interval must stay inside track');
      if (releaseSave) await new Promise(resolve => { releaseSave.resolve = resolve; });
      annotations.push({ id: 'saved', ...opts.body, actor: 'reviewer' }); return {};
    }
    if (opts.method === 'DELETE') { annotations.length = 0; return {}; }
    throw new Error('unexpected request ' + path);
  },
  job: async (kind, params) => { jobs.push({ kind, params }); return { job: { id: 'job1' } }; },
};
plugin.activate(ctx);
const flush = async () => { await new Promise(r => setTimeout(r, 5)); };
const click = async text => {
  const button = [...document.querySelectorAll('button')].find(b => b.textContent === text);
  assert.ok(button, 'missing button ' + text); assert.equal(button.disabled, false);
  button.click(); await flush();
};
await flush();
assert.ok(document.body.textContent.includes('Annotate action interval'));
events.get('drawn')({ g: {}, view: { scale: 1 } });
assert.equal(entriesCalls, 0, 'an empty action overlay should not scan visible tracks');
assert.ok(commands.some(c => c.keys.includes('[')) && commands.some(c => c.keys.includes(']')));
await click('Mark start [');
store.set({ frame: 60 });
await click('Mark end ]');
await click('Recognize interval');
assert.deepEqual(jobs[0], { kind: 'recognize', params: { stream: 'cam1', track: 'worker', start_frame: 10, end_frame: 30, crop_scale: 1.1 } });
await completions.shift()({ state: 'done', result: { prediction: { stream: 'cam1', track: 'worker', start_frame: 10, end_frame: 30, label: 'using_phone', evidence: { scores, ranking: Object.keys(scores), frames: [12, 17, 22, 27] } } } });
assert.ok(document.body.textContent.includes('0.5500'));
assert.equal(annotations.length, 0, 'model output was saved without review');
assert.ok(document.body.textContent.includes('Suggested action: using phone'));
store.set({ frame: 20 });
const drawn = [];
const g = { save() {}, restore() {}, fillRect() {}, measureText: t => ({ width: t.length }), fillText: t => drawn.push(t) };
events.get('drawn')({ g, view: { scale: 1 } });
assert.ok(drawn.includes('using phone (suggested)'));
saveError = true;
await click('Save reviewed interval');
assert.ok(document.body.textContent.includes('Could not save: interval must stay inside track'));
assert.equal(annotations.length, 0);
saveError = false;
await click('Save reviewed interval');
assert.equal(annotations.length, 1);
assert.deepEqual([annotations[0].start_frame, annotations[0].end_frame], [10, 30]);
assert.ok(annotations[0].evidence);
assert.ok(document.body.textContent.includes('Action interval saved.'));
assert.ok(document.body.textContent.includes('Current action: using phone'));
drawn.length = 0;
store.set({ tool: 'inspect' });
events.get('drawn')({ g, view: { scale: 1 } });
assert.ok(drawn.includes('using phone'), 'saved action should be visible outside Actions tool');
store.set({ tool: 'actions' });
await click('Play interval');
assert.equal(store.get('frame'), 20);
assert.equal(store.get('playing'), true);
assert.equal(videoPlaying, true, 'interval playback did not start the video');
store.set({ frame: 60 });
assert.equal(store.get('playing'), false, 'interval playback did not stop');
assert.equal(videoPlaying, false, 'the video continued past the interval');
await click('Play interval');
app.pause();
app.playOn();
store.set({ frame: 61 });
assert.equal(videoPlaying, true, 'a manually paused interval stopped regular playback');
app.pause();
await click('cam1:worker · using_phone');
assert.ok(document.body.textContent.includes('Edit action interval'));
await click('Delete');
assert.equal(annotations.length, 0);
assert.ok(document.body.textContent.includes('Annotate action interval'), 'deleting an edited interval must exit edit mode');
// A slow save must not clear a newer draft after the user changes selection.
releaseSave = {};
await click('Save reviewed interval');
assert.ok(releaseSave.resolve);
store.set({ selection: new Set() });
store.set({ selection: new Set([9]) });
await click('Recognize interval');
await completions.shift()({ state: 'done', result: { prediction: { stream: 'cam1', track: 'worker', start_frame: 10, end_frame: 30, label: 'mopping', evidence: { scores, ranking: Object.keys(scores), frames: [12, 17, 22, 27] } } } });
assert.ok(document.body.textContent.includes('Suggested action: mopping'));
releaseSave.resolve();
await flush();
assert.ok(document.body.textContent.includes('Suggested action: mopping'), 'old save cleared the new draft');
assert.ok(!document.body.textContent.includes('Action interval saved.'), 'old save reported success on the new draft');
await click('Scan tracks…');
await click('Start scan');
assert.equal(jobs.at(-1).kind, 'auto');
assert.deepEqual(jobs.at(-1).params.tracks, [{ stream: 'cam1', track: 'worker' }]);
await completions.shift()({ state: 'done', result: { message: 'scan complete' } });
await click('Export AVA / ActivityNet / CVAT…');
await click('Export');
assert.equal(jobs.at(-1).kind, 'export:dataset');
await completions.shift()({ state: 'done', result: { download_path: 'actions.zip', message: 'ready' } });
assert.ok(document.querySelector('a[href="/download/actions.zip"]'));
await click('Check');
assert.ok(document.body.textContent.includes('Connected · InternVideo2'));
await click('Add action…');
const nameInput = document.querySelector('.modal input');
const descriptionInput = document.querySelector('.modal textarea');
await click('Add action');
assert.match(document.querySelector('.modal [role="alert"]').textContent, /Enter an action name/);
nameInput.value = '!!!';
await click('Add action');
assert.match(document.querySelector('.modal [role="alert"]').textContent, /Enter an action name/);
nameInput.value = 'Using Phone';
await click('Add action');
assert.match(document.querySelector('.modal [role="alert"]').textContent, /already exists/);
nameInput.value = 'a'.repeat(81);
await click('Add action');
assert.match(document.querySelector('.modal [role="alert"]').textContent, /up to 80/);
nameInput.value = 'making coffee';
descriptionInput.value = 'x'.repeat(501);
await click('Add action');
assert.match(document.querySelector('.modal [role="alert"]').textContent, /500 characters/);
descriptionInput.value = '';
nameInput.value = '  Making  Coffee  ';
settingsConflict = true;
await click('Add action');
assert.match(document.querySelector('.modal [role="alert"]').textContent, /changed elsewhere/);
await click('Add action');
assert.equal(document.querySelector('.modal'), null);
assert.deepEqual(serverSettings.prompts.making_coffee, ['A person is making coffee.']);
assert.ok(serverSettings.prompts.external_action, 'retry lost another user’s action');
assert.ok([...document.querySelectorAll('option')].some(o => o.value === 'making_coffee' && o.selected));
await click('Add action…');
document.querySelector('.modal input').value = 'Making-a-burger';
document.querySelector('.modal textarea').value = 'A cook assembles a burger at the counter.';
await click('Add action');
assert.deepEqual(serverSettings.prompts.making_a_burger, ['A cook assembles a burger at the counter.']);
events.get('tool')({ id: 'actions' });
await flush();
assert.ok([...document.querySelectorAll('option')].some(o => o.value === 'making_a_burger'), 'action did not survive reload');
await click('Add action…');
document.querySelector('.modal input').value = 'cancelled action';
await click('Cancel');
assert.ok(!serverSettings.prompts.cancelled_action);
while (Object.keys(serverSettings.prompts).length < 32) {
  const n = Object.keys(serverSettings.prompts).length;
  serverSettings.prompts[`extra_${n}`] = ['A person acts.'];
}
serverSettings.version++;
events.get('tool')({ id: 'actions' });
await flush();
await click('Add action…');
document.querySelector('.modal input').value = 'one more action';
await click('Add action');
assert.match(document.querySelector('.modal [role="alert"]').textContent, /maximum of 32/);
await click('Cancel');
store.set({ selection: new Set() });
assert.equal([...document.querySelectorAll('button')].find(b => b.textContent === 'Recognize interval').disabled, true);
console.log('Actions UI passed: source-frame mapping, inference preview, explicit save, edit/delete, interval playback and selection guard.');
dom.window.close();
