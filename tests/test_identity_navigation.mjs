// Exercise the Identity commands with a controllable server and playhead.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const source = readFileSync(new URL('../plugins/identity/web/identity.js', import.meta.url));
const { default: identity } = await import(`data:text/javascript;base64,${source.toString('base64')}`);

const commands = new Map();
const listeners = new Map();
const opHandlers = [];
const calls = [];
const shown = [];
const notices = [];
let capture = null;
let frame = 0;
let revision = '1';
let stops = [10, 20, 40, 60, 70, 80, 90];
let holdResponse;

globalThis.localStorage = { getItem: () => null };
globalThis.window = { quorum: {
  renderInspector() {}, pause() {}, setFrame(value) { frame = value; },
}};
identity.activate({
  store: { get: (key) => ({ capture, frame, tool: 'identity' })[key] },
  display: { query: '' },
  on: (name, fn) => listeners.set(name, [...(listeners.get(name) || []), fn]),
  onOp: (fn) => opHandlers.push(fn),
  registerCommand: ({ id, run }) => commands.set(id, run),
  registerColorMode() {}, registerStyler() {}, setPickHandler() {},
  registerLaneDecorator() {}, registerInspector() {}, invalidate() {},
  toast: (title) => { notices.push(title); return { remove() {} }; },
  reveal: async (objects, options) => {
    frame = options.frame;
    shown.push(frame);
    return { shown: objects };
  },
  call: async (path) => {
    const params = new URL(path, 'http://quorum.test').searchParams;
    const from = Number(params.get('frame'));
    const direction = Number(params.get('direction'));
    const limit = Number(params.get('limit'));
    calls.push({ from, direction, limit });
    const eligible = stops.filter((f) => (f - from) * direction >= 0);
    const result = {
      revision,
      problems: (direction > 0 ? eligible : eligible.reverse()).slice(0, limit)
        .map((f) => ({ frame: f, kind: 'unset', objects: [f] })),
    };
    if (holdResponse) await holdResponse;
    return result;
  },
});
capture = { id: 1, layers: [{ type: 'mask.rle' }] };
const next = commands.get('next');
const previous = commands.get('prev');
frame = 15;
await next();
assert.equal(shown.at(-1), 20);
assert.equal(calls.at(-1).limit, 1, 'refill only the consumed slot');
frame = 0;
await next();
assert.equal(shown.at(-1), 10, 'a seek before the batch must search from the new position');
frame = 0;
await previous();
assert.equal(calls.at(-1).from, -1);
assert.equal(notices.at(-1), 'Nothing left');

let release;
holdResponse = new Promise((resolve) => { release = resolve; });
frame = 85;
const inFlight = next();
stops = [10, 20, 40, 60, 70, 80, 88];
revision = '2';
for (const onOp of opHandlers) onOp({ kind: 'ignore_zones.set' });
release();
await inFlight;
holdResponse = null;
assert.equal(frame, 85, 'discard a response superseded by an edit');
await next();
assert.equal(shown.at(-1), 88);
let finishWrite;
const pendingWrite = new Promise((resolve) => { finishWrite = resolve; });
for (const onWrite of listeners.get('problem-write')) onWrite(pendingWrite);
frame = 0;
const whileWriting = next();
assert.equal(frame, 0, 'do not navigate through uncommitted edits');
stops = [20, 40];
revision = '3';
finishWrite();
await whileWriting;
assert.equal(frame, 20);
capture = null;
