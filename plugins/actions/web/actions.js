// Track-linked action annotation. Model output stays a preview until reviewed.
export default {
  id: 'actions',
  activate(ctx) {
    const app = () => window.quorum;
    const cap = () => ctx.store.get('capture');
    const S = { annotations: [], settings: null, status: null, start: 0, end: 5,
      label: 'using_phone', note: '', edit: null, prediction: null, busy: false,
      crop: 1.1, downloads: [], request: 0, loadRequest: 0, saveMessage: '', saving: false, byTrack: new Map() };
    const redraw = () => { app().renderInspector(); ctx.invalidate();
      if (ctx.timeline) ctx.timeline.lanesDirty = true; };
    const target = () => {
      const ids = [...(ctx.store.get('selection') || [])];
      return ids.length === 1 ? ctx.objectOf(ids[0]) : null;
    };
    const data = () => app().primaryData();
    const map = (stream, f) => data()?.mapFrame(stream, f) ?? f;
    const unmap = (stream, f) => data()?.unmapFrame(stream, f) ?? f;
    const clearPrediction = () => { S.prediction = null; S.request++; };
    const trackKey = (stream, track) => JSON.stringify([stream, track]);
    const indexAnnotations = () => {
      S.byTrack = new Map();
      for (const a of S.annotations) {
        const key = trackKey(a.stream, a.track);
        if (!S.byTrack.has(key)) S.byTrack.set(key, []);
        S.byTrack.get(key).push(a);
      }
    };
    const forTrack = o => S.byTrack.get(trackKey(o.stream, o.key)) || [];
    const load = async () => {
      const cid = cap()?.id;
      if (!cid) return;
      const request = ++S.loadRequest;
      try {
        const r = await ctx.call(`/${cid}/state`, { quiet: true });
        if (cap()?.id !== cid || request !== S.loadRequest) return;
        S.annotations = r.annotations; S.settings = r.settings; indexAnnotations();
        redraw();
      } catch (e) { ctx.toast('Cannot load actions', e.message, 'err'); }
    };
    const check = async () => {
      const cid = cap()?.id;
      if (!cid) return;
      S.status = { why: 'Checking InternVideo service…' }; redraw();
      try {
        const r = await ctx.call(`/${cid}/status`, { quiet: true });
        if (cap()?.id === cid) S.status = r;
      } catch (e) { S.status = { ok: false, why: e.message }; }
      redraw();
    };
    const interval = () => {
      const o = target();
      if (!o) throw new Error('Select exactly one track. Alt-click selects a single track.');
      if (S.sourceRange?.stream === o.stream && S.sourceRange?.track === o.key) return { ...S.sourceRange };
      const c = cap(), st = c.streams.find(s => s.key === o.stream);
      const first = Math.round(Number(S.start) * c.fps), last = Math.round(Number(S.end) * c.fps);
      if (!Number.isFinite(first) || !Number.isFinite(last) || first < 0 || last <= first || last > c.n_frames)
        throw new Error('Choose a start and end inside the capture; the end is exclusive.');
      const start = map(o.stream, first);
      const end = last === c.n_frames ? st.n_frames : map(o.stream, last);
      return { stream: o.stream, track: o.key, start_frame: start, end_frame: end };
    };
    const run = fn => async () => {
      try { await fn(); } catch (e) { ctx.toast('Actions', e.message || String(e), 'err'); }
    };
    const save = async () => {
      if (S.saving) return;
      S.saving = true; S.saveMessage = ''; redraw();
      const cid = cap()?.id, selectedId = target()?.id, request = S.request;
      const sameDraft = () => cap()?.id === cid && target()?.id === selectedId && S.request === request;
      try {
        const body = { ...interval(), label: S.label, note: S.note, ...(S.edit ? { id: S.edit } : {}) };
        if (S.prediction) body.evidence = S.prediction.evidence;
        await ctx.call(`/${cid}/annotations`, { method: 'POST', body });
        if (sameDraft()) {
          S.edit = null; clearPrediction();
          S.saveMessage = 'Action interval saved.';
        }
        if (cap()?.id === cid) await load();
      } catch (e) {
        if (sameDraft()) S.saveMessage = `Could not save: ${e.message || String(e)}`;
        ctx.toast('Cannot save action interval', e.message || String(e), 'err');
      } finally { S.saving = false; redraw(); }
    };
    const watch = (job, onDone) => {
      const cid = cap().id;
      app().watchJob(job, async j => {
        if (cap()?.id !== cid) return;
        S.busy = false;
        if (j.state === 'done') await onDone(j.result || {});
        else ctx.toast('Action job ' + j.state, j.message || '', j.state === 'failed' ? 'err' : '');
        redraw();
      });
    };
    const recognize = run(async () => {
      const body = interval();
      clearPrediction(); const request = S.request;
      const { job } = await ctx.job('recognize', { ...body, crop_scale: Number(S.crop) });
      S.busy = true; redraw();
      watch(job, result => {
        if (request !== S.request) return;
        S.prediction = result.prediction;
        S.label = result.prediction.label;
      });
    });
    const mark = end => {
      const seconds = ctx.store.get('frame') / cap().fps;
      if (end) S.end = seconds; else S.start = seconds;
      S.sourceRange = null; clearPrediction(); redraw();
    };
    const choose = async a => {
      const o = ctx.findObject(a.stream, a.track);
      if (!o) return ctx.toast('Track unavailable', a.stale_reason || 'This track has been removed.', 'warn');
      const revealed = await ctx.reveal([o.id], { frame: unmap(a.stream, a.start_frame) });
      if (!revealed.shown.includes(o.id)) {
        return ctx.toast('Track hidden', 'Show this track or its class before editing its action interval.', 'warn');
      }
      S.start = unmap(a.stream, a.start_frame) / cap().fps;
      const st = cap().streams.find(s => s.key === a.stream);
      S.end = (a.end_frame >= st.n_frames ? cap().n_frames : unmap(a.stream, a.end_frame)) / cap().fps;
      S.label = a.label; S.note = a.note || ''; S.edit = a.id;
      S.sourceRange = { stream: a.stream, track: a.track, start_frame: a.start_frame, end_frame: a.end_frame };
      clearPrediction(); redraw();
    };
    const auto = run(async () => {
      const spec = ctx.manifest.provides.jobs.find(j => j.kind === 'auto').params;
      const form = ctx.ui.form(spec, { crop_scale: Number(S.crop) });
      const h = ctx.h;
      const scope = h('select', {}, h('option', { value: 'selected' }, 'Selected track, marked interval'),
        h('option', { value: 'all' }, 'All person tracks, entire capture'));
      const go = await ctx.ui.modal({ title: 'Auto-annotate actions', ok: 'Start scan', content: [
        h('p', { class: 'hint' }, 'Scan existing tracks. Suggestions appear in Review for acceptance or rejection. Recorder holes and track gaps end a clip.'),
        scope, form.el] });
      if (!go) return;
      let params = { ...form.values };
      if (scope.value === 'selected') {
        const t = interval(); params = { ...params, tracks: [{ stream: t.stream, track: t.track }],
          start_frame: t.start_frame, end_frame: t.end_frame };
      }
      const { job } = await ctx.job('auto', params);
      watch(job, async result => { ctx.toast('Action scan complete', result.message); ctx.emit('proposals'); await load(); });
      redraw();
    });
    const addAction = run(async () => {
      const cid = cap()?.id;
      if (!S.settings) await load();
      if (!cid || cap()?.id !== cid || !S.settings) throw new Error('Action settings are not available. Try again.');
      const h = ctx.h;
      const name = h('input', { type: 'text', placeholder: 'e.g. making coffee', maxLength: 100, style: { width: '100%' } });
      const prompt = h('textarea', { rows: 3, maxLength: 500, placeholder: 'Optional: A person is making coffee at a coffee machine.', style: { width: '100%' } });
      const error = h('p', { class: 'hint', role: 'alert' });
      let saving = false;
      await ctx.ui.modal({ title: 'Add an action', ok: 'Add action', content: [
        h('p', { class: 'hint' }, 'Add an action for this capture. The model ranks it alongside the other actions; review its suggestions.'),
        h('label', { class: 'field' }, 'Action name', name),
        h('p', { class: 'hint' }, 'Use English letters, numbers, spaces, hyphens or underscores. For example: making coffee.'),
        h('label', { class: 'field' }, 'Model description (optional)', prompt),
        h('p', { class: 'hint' }, 'Describe what a person is doing in English. If left blank, a description is created from the action name.'), error],
        onOk: async () => {
          if (saving) return false;
          if (cap()?.id !== cid) { error.textContent = 'The capture changed. Close this dialog and try again.'; return false; }
          const label = name.value.trim().toLowerCase().replace(/[\s-]+/g, '_');
          if (!label || !/^[a-z0-9_]+$/.test(label) || !/[a-z0-9]/.test(label) || label.length > 80) {
            error.textContent = 'Enter an action name of up to 80 letters or numbers, using only spaces, hyphens or underscores.'; return false;
          }
          const current = S.settings;
          if (!current) { error.textContent = 'Action settings are not available. Try again.'; return false; }
          if (Object.hasOwn(current.prompts, label)) { error.textContent = 'That action already exists.'; return false; }
          if (Object.keys(current.prompts).length >= 32) { error.textContent = 'This capture already has the maximum of 32 actions.'; return false; }
          const phrase = prompt.value.trim() || `A person is ${label.replaceAll('_', ' ')}.`;
          if (phrase.length > 500) { error.textContent = 'The model description must be at most 500 characters.'; return false; }
          saving = true; error.textContent = '';
          try {
            const updated = await ctx.call(`/${cid}/settings`, { method: 'PUT', quiet: true,
              body: { url: current.url, prompts: { ...current.prompts, [label]: [phrase] }, version: current.version } });
            if (cap()?.id === cid) {
              if (!S.settings || S.settings.version <= updated.version) S.settings = updated;
              // Supersede any state request started before the write, then read
              // the latest settings so a concurrent editor cannot be lost.
              await load();
              if (cap()?.id === cid) {
                if (Object.hasOwn(S.settings?.prompts || {}, label)) S.label = label;
                S.saveMessage = ''; clearPrediction();
                redraw();
                ctx.toast('Action added', `${label.replaceAll('_', ' ')} is ready to recognize or label.`);
              }
            }
            return true;
          } catch (e) {
            if (e.status === 409 && cap()?.id === cid) {
              await load();
              error.textContent = 'Action settings changed elsewhere. Review your entry and click Add action again.';
            } else error.textContent = e.message || String(e);
            return false;
          } finally { saving = false; }
        } });
    });
    const configure = run(async () => {
      if (!S.settings) await load();
      const h = ctx.h;
      const url = h('input', { value: S.settings?.url || '', placeholder: 'http://100.x.y.z:32951', style: { width: '100%' } });
      const prompts = h('textarea', { rows: 16, style: { width: '100%', fontFamily: 'monospace' } },
        JSON.stringify(S.settings?.prompts || {}, null, 2));
      await ctx.ui.modal({ title: 'InternVideo connection and action prompts', ok: 'Save', wide: true,
        content: [h('label', {}, 'Model service URL', url), h('p', { class: 'hint' },
          'This annotation server connects to the URL. For remote clients use the GPU server’s Tailscale address. Include “other” prompts for background activities.'),
          h('label', {}, 'Action prompts (JSON)', prompts)],
        onOk: async () => {
          try {
            const body = { url: url.value.trim(), prompts: JSON.parse(prompts.value), version: S.settings.version };
            S.settings = await ctx.call(`/${cap().id}/settings`, { method: 'PUT', body });
            clearPrediction(); await check(); return true;
          } catch (e) { ctx.toast('Cannot save settings', e.message, 'err'); return false; }
        } });
    });
    const exportData = run(async () => {
      const form = ctx.ui.form({ format: { type: 'string', default: 'all', label: 'Format: all / ava / activitynet / cvat' },
        subset: { type: 'string', default: 'training', label: 'Split: training / validation / testing' } });
      if (!await ctx.ui.modal({ title: 'Export reviewed action intervals', content: form.el, ok: 'Export' })) return;
      const { job } = await ctx.job('export:dataset', form.values);
      watch(job, result => { S.downloads.unshift(result.download_path); ctx.toast('Action dataset ready', result.message); });
    });

    let opened = null;
    ctx.on('capture', () => {
      if (opened !== cap()?.id) {
        opened = cap()?.id; S.annotations = []; indexAnnotations(); S.settings = null; S.status = null; S.downloads = [];
        S.edit = null; S.sourceRange = null; S.start = 0; S.end = Math.min(5, cap().n_frames / cap().fps);
        S.busy = false; clearPrediction();
      }
      if (app().socket?.handlers) app().socket.handlers.actions = load;
      load();
    });
    ctx.on('tool', t => {
      if (t?.id === 'actions') { load(); check(); }
      else S.playInterval = false;
    });
    ctx.onOp(op => { if (['actions.', 'masks.', 'ignore_zones.'].some(prefix => op.kind?.startsWith(prefix))) load(); });
    ctx.store.on('selection', () => { S.saveMessage = ''; S.edit = null; S.sourceRange = null; clearPrediction(); redraw(); });
    ctx.registerCommand({ id: 'mark-start', title: 'Mark action start', keys: ['['], tool: 'actions', run: () => mark(false) });
    ctx.registerCommand({ id: 'mark-end', title: 'Mark action end', keys: [']'], tool: 'actions', run: () => mark(true) });

    ctx.registerLaneDecorator(({ g, stream, y, h, x0, w, cap: c }) => {
      if (ctx.store.get('tool') !== 'actions') return;
      if (target()?.stream === stream.key) {
        g.fillStyle = '#ffd166';
        g.fillRect(x0 + Number(S.start) * c.fps / c.n_frames * w, y,
          Math.max(0, (Number(S.end) - Number(S.start)) * c.fps / c.n_frames * w), 2);
      }
      for (const a of S.annotations.filter(a => a.stream === stream.key && !a.stale_reason)) {
        const x = unmap(a.stream, a.start_frame) / c.n_frames;
        const end = unmap(a.stream, a.end_frame) / c.n_frames;
        g.fillStyle = ctx.keyColor(a.label);
        g.fillRect(x0 + x * w, y + h - 4, Math.max(2, (end - x) * w), 4);
      }
    });
    ctx.on('drawn', ({ g, view }) => {
      if (!S.annotations.length && !S.prediction) return;
      const frame = ctx.store.get('frame'), selected = S.prediction ? target() : null;
      for (const entry of ctx.entriesAt(frame)) {
        const o = entry.object;
        const sourceFrame = map(o.stream, frame);
        const labels = forTrack(o).filter(a => !a.stale_reason &&
          a.start_frame <= sourceFrame && sourceFrame < a.end_frame).map(a => a.label);
        const p = S.prediction;
        if (p && selected?.id === o.id && p.stream === o.stream && p.track === o.key &&
            p.start_frame <= sourceFrame && sourceFrame < p.end_frame)
          labels.push(`${S.label} (suggested)`);
        if (!labels.length || !entry.payload?.box) continue;
        const cell = cap().layout?.cells?.find(c => c.stream === o.stream);
        if (!cell) continue;
        const [x, y] = entry.payload.box;
        const st = cap().streams.find(s => s.key === o.stream);
        if (!st?.width || !st?.height) continue;
        const text = [...new Set(labels)].map(l => l.replaceAll('_', ' ')).join(', ');
        const tx = cell.x + x * cell.w / st.width, ty = cell.y + y * cell.h / st.height;
        g.save(); g.font = `${12 / view.scale}px sans-serif`;
        g.fillStyle = 'rgba(0,0,0,.8)';
        g.fillRect(tx, ty, g.measureText(text).width + 8 / view.scale, 18 / view.scale);
        g.fillStyle = '#65e3bd'; g.fillText(text, tx + 4 / view.scale, ty + 13 / view.scale); g.restore();
      }
    });

    ctx.registerInspector('actions', () => {
      const h = ctx.h, o = target();
      const button = (label, onclick, disabled = false, cls = '') => h('button', { class: `btn sm ${cls}`, onclick, disabled }, label);
      const field = (label, value, change, type = 'number', invalidates = true) => h('label', { class: 'field' }, label,
        h('input', { type, value, step: type === 'number' ? '0.001' : undefined,
          oninput: e => { change(e.target.value); if (invalidates) clearPrediction(); } }));
      const labels = Object.keys(S.settings?.prompts || { using_phone: [], cleaning_table: [], mopping: [], cleaning_floor: [], other: [] });
      if (!labels.includes(S.label)) labels.push(S.label);
      const select = h('select', { onchange: e => { S.label = e.target.value; ctx.invalidate(); } },
        ...labels.map(l => h('option', { value: l, selected: l === S.label }, l.replaceAll('_', ' '))));
      const live = (ctx.store.get('jobs') || []).filter(j => j.plugin === 'actions' && ['queued', 'running'].includes(j.state));
      const current = o ? forTrack(o) : S.annotations;
      const p = S.prediction;
      const frame = ctx.store.get('frame');
      const active = o ? current.filter(a => !a.stale_reason && a.start_frame <= map(o.stream, frame) && map(o.stream, frame) < a.end_frame) : [];
      return h('div', {},
        ctx.ui.panel('InternVideo2', [h('div', { class: 'hint' }, S.status?.ok ? 'Connected · InternVideo2 Stage 2 1B' : S.status?.why || 'Configure and check the model service.'),
          h('div', { class: 'row wrap' }, button('Add action…', addAction), button('Connection & prompts', configure), button('Check', check))]),
        ctx.ui.panel(S.edit ? 'Edit action interval' : 'Annotate action interval', [
          h('div', { class: 'hint' }, o ? `${o.stream} · track ${o.key}` : 'Select one track in the video (Alt-click).'),
          o ? h('p', {}, active.length ? `Current action: ${active.map(a => a.label.replaceAll('_', ' ')).join(', ')}` : 'No saved action at the current frame.') : null,
          p ? h('p', {}, `Suggested action: ${p.label.replaceAll('_', ' ')} · review before saving`) : null,
          h('p', { class: 'hint' }, 'Times are capture seconds. Mark the interval during playback; the end is exclusive.'),
          field('Start (seconds)', S.start, v => { S.start = v; S.sourceRange = null; }),
          field('End (seconds)', S.end, v => { S.end = v; S.sourceRange = null; }),
          h('div', { class: 'row wrap' }, button('Mark start [', () => mark(false)), button('Mark end ]', () => mark(true)),
            button('Play interval', run(async () => {
              interval();
              S.playInterval = false;
              app().setFrame(Math.round(S.start * cap().fps));
              S.playInterval = true;
              app().playOn();
            }))),
          field('Crop context scale', S.crop, v => { S.crop = v; }),
          button('Recognize interval', recognize, !o || S.busy, 'primary'),
          p ? h('div', {}, h('p', { class: 'hint' }, 'Suggested ranking · cosine similarity'),
            h('div', { class: 'row wrap' }, ...(p.preview_images || []).map((image, i) =>
              h('button', { class: 'btn action-preview', title: `Show source frame ${p.evidence.frames[i]}`,
                'aria-label': `Show source frame ${p.evidence.frames[i]}`,
                onclick: () => app().setFrame(unmap(p.stream, p.evidence.frames[i])) },
                h('img', { src: `data:image/jpeg;base64,${image}`, alt: `Model crop ${i + 1}`, width: 96, height: 96 })))),
            ...p.evidence.ranking.map(l => ctx.ui.stat(l, p.evidence.scores[l].toFixed(4))),
            h('p', { class: 'hint' }, 'Scores compare these prompts; they are not probabilities. Review the clip before saving.')) : null,
          h('label', { class: 'field' }, 'Action', select), field('Note', S.note, v => { S.note = v; }, 'text', false),
          h('div', { class: 'row wrap' }, button(S.saving ? 'Saving…' : S.edit ? 'Update interval' : 'Save reviewed interval', save, !o || S.saving, 'primary'),
            button('New interval', () => { S.edit = null; S.sourceRange = null; S.note = ''; clearPrediction(); redraw(); }),
            button('Undo', () => ctx.undo('actions.'))),
          S.saveMessage ? h('p', { class: 'hint', role: 'status' }, S.saveMessage) : null]),
        ctx.ui.panel('Auto-annotate', [h('p', { class: 'hint' }, 'Scan selected track intervals or all existing tracks. Review suggestions in the Review tab.'),
          button('Scan tracks…', auto), ...live.map(j => h('div', {}, h('p', {}, `${Math.round(j.progress * 100)}% · ${j.message}`),
            button('Stop', () => ctx.api.cancelJob(j.id))))]),
        ctx.ui.panel(`Action intervals · ${current.length}`, current.length ? current.map(a => h('div', { class: 'item' },
          h('div', { class: 'grow' }, h('button', { class: 'btn sm', onclick: () => choose(a) }, `${a.stream}:${a.track} · ${a.label}`),
            h('div', { class: 'hint' }, `source frames [${a.start_frame}, ${a.end_frame}) · ${a.actor}`),
            a.stale_reason ? h('div', { class: 'hint' }, `Needs review: ${a.stale_reason}`) : null),
          button('Delete', run(async () => {
            await ctx.call(`/${cap().id}/annotations/${encodeURIComponent(a.id)}`, { method: 'DELETE' });
            if (S.edit === a.id) { S.edit = null; S.sourceRange = null; S.note = ''; clearPrediction(); }
            S.saveMessage = ''; await load();
          }), false, 'danger')))
          : h('p', { class: 'hint' }, 'No saved action intervals for this selection.')),
        ctx.ui.panel('Dataset export', [button('Export AVA / ActivityNet / CVAT…', exportData),
          h('p', { class: 'hint' }, 'Only reviewed intervals are exported. Unannotated time remains unknown. Downloads are also available in Data → Exports.'),
          ...S.downloads.map(path => h('a', { class: 'btn sm', href: ctx.api.exportUrl(path), download: '' }, 'Download dataset zip'))]));
    });
    // Stop playback at the marked endpoint without altering the global Space key.
    let activeKey = '';
    ctx.store.on('playing', () => {
      if (!ctx.store.get('playing')) S.playInterval = false;
    });
    ctx.store.on('frame', () => {
      const o = target(), f = ctx.store.get('frame');
      const key = o ? forTrack(o).filter(a => !a.stale_reason &&
        a.start_frame <= map(o.stream, f) && map(o.stream, f) < a.end_frame).map(a => a.id).join('|') : '';
      if (key !== activeKey) { activeKey = key; app().renderInspector(); }
      if (ctx.store.get('tool') === 'actions' && ctx.store.get('playing') && S.playInterval && ctx.store.get('frame') >= Number(S.end) * cap().fps) {
        app().pause();
      }
    });
    if (cap()) load();
  },
};
