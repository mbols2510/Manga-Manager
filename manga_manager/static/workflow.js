(() => {
  const W = window.WF;
  const $ = (s) => document.querySelector(s);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const ICONS = {
    trigger: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    source: '<ellipse cx="12" cy="6" rx="7" ry="3"/><path d="M5 6v6c0 1.7 3.1 3 7 3s7-1.3 7-3V6M5 12v6c0 1.7 3.1 3 7 3s7-1.3 7-3v-6"/>',
    logic: '<path d="M12 3v7M12 10l-6 5v6M12 10l6 5v6"/>',
    library: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    action: '<path d="M14 3H6v18h12V7z"/><path d="M14 3v4h4M9 14h6M12 11v6"/>',
    http: '<path d="M21 12a9 9 0 1 1-3-6.7"/><path d="M21 4v5h-5"/>',
    notify: '<path d="M6 16v-5a6 6 0 0 1 12 0v5l2 2H4z"/><path d="M10 21h4"/>',
    step: '<path d="M8 6 4 12l4 6M16 6l4 6-4 6M13 5l-2 14"/>',
    noop: '<path d="M5 12h14M13 6l6 6-6 6"/>',
    covers: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="2"/><path d="m21 16-5-5-9 9"/>',
  };
  const DESC = {
    schedule: 'Starts a run on a timer. The next run is planned this long after the previous one ends.',
    read: 'Loads the Suwayomi library: every manga with its categories and the download queue. The connection is set on the Settings page.',
    aliases: 'Adds every manga of the official category to the aliases (the Kavita source is still to be set, nothing is moved until then), and every manga of the ADULT / ADULT_COMPLETE categories without an official or uncensored version as “No official yet”. Those are still processed as normal. Titles that already have an official version, and hidden ones, are left out. Manage them on the Aliases page.',
    queue: 'A manga is only moved when its folder has been quiet for a while and Suwayomi has nothing of it queued. Otherwise it waits for the next run.',
    wait: 'Nothing happens to a manga that is still downloading. It is picked up on a later run.',
    match: 'Finds the Kavita series for a manga: through its alias first, then by name. Manga with an alias that has no Kavita source yet are skipped.',
    route: 'The Suwayomi category decides the Kavita library and the folder. A category matches by prefix, so “Regular” also matches “Regular - Weekly”. The first library that matches wins.',
    move: 'Moves the finished chapters into the library folder of the series. This step is fixed so files always end up where Kavita expects them.',
    scan: 'Asks Kavita to import what was moved. Scans wait for each other.',
    covers: 'Gives every Kavita series its Suwayomi cover. The original file is read straight from Suwayomi’s thumbnails folder, with no conversion and no copy.',
    notify: 'One ntfy message and Discord card per manga. The texts are set on the Settings page.',
    novels: 'Light novels (work in progress, off by default). Epub files that another app drops as <input>/<Series>/<file>.epub are moved into the Fanfiction, +18 Fanfiction or Light novels library, Kavita is scanned, and the update shows on the dashboard under Novels. Novels have no aliases and no Suwayomi cover. Their notifications use their own ntfy topic and Discord channel, with the library name instead of “Manga”. Set in the novels section of config.yml.',
  };
  const VARS = {
    after_move: '<code>{title}</code> <code>{category}</code> <code>{chapters}</code> <code>{count}</code> <code>{new}</code> <code>{destination}</code>',
    after_run: '<code>{summary}</code> <code>{moved}</code> <code>{errors}</code>',
  };

  const T = 88, PX = 200, PY = 190, M = 90;
  let data = null, sel = null, view = { k: 1, x: 0, y: 0 }, pos = {}, timer = null;
  const view$ = $('#wf-view'), world = $('#wf-world'), nodesEl = $('#wf-nodes'), edgesEl = $('#wf-edges'), panel = $('#wf-panel');

  let toastTimer;
  function toast(msg) {
    const t = $('#toast'); t.textContent = msg; t.classList.remove('hidden');
    clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.add('hidden'), 3600);
  }
  async function api(method, path, body) {
    const res = await fetch(W.api + path, { method, headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined });
    if (res.status === 401) { location.href = 'login'; throw new Error('login required'); }
    const out = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(out.error || `HTTP ${res.status}`);
    return out;
  }

  // ---------------------------------------------------------------- layout
  function layout() {
    pos = {};
    ['schedule', 'read', 'aliases', 'queue', 'match', 'route'].forEach((id, i) => { pos[id] = { x: M + i * PX, y: M }; });
    pos.wait = { x: M + 3 * PX, y: M + PY };
    const libs = data.nodes.filter((n) => n.lane === 'libs');
    libs.forEach((n, i) => { pos[n.id] = { x: M + 6 * PX, y: M + i * PY }; });
    const by = M + Math.max(libs.length, 2) * PY;
    data.nodes.filter((n) => n.lane === 'bottom').forEach((n, i) => { pos[n.id] = { x: M + i * PX, y: by }; });
    pos._gutter = by - 34;
    // novel libraries: a column to the right of "File novels", below the bottom row
    data.nodes.filter((n) => n.lane === 'novel').forEach((n, i) => { pos[n.id] = { x: pos.novels.x + PX, y: by + (i + 1) * PY }; });
  }
  const out = (n) => ({ x: pos[n].x + T, y: pos[n].y + T / 2 });
  const inn = (n) => ({ x: pos[n].x, y: pos[n].y + T / 2 });

  function rounded(pts, r = 14) {
    let d = `M${pts[0][0]},${pts[0][1]}`;
    for (let i = 1; i < pts.length - 1; i++) {
      const [px, py] = pts[i - 1], [cx, cy] = pts[i], [nx, ny] = pts[i + 1];
      const l1 = Math.hypot(cx - px, cy - py), l2 = Math.hypot(nx - cx, ny - cy), rr = Math.min(r, l1 / 2, l2 / 2);
      d += ` L${cx - ((cx - px) / l1) * rr},${cy - ((cy - py) / l1) * rr} Q${cx},${cy} ${cx + ((nx - cx) / l2) * rr},${cy + ((ny - cy) / l2) * rr}`;
    }
    const last = pts[pts.length - 1];
    return d + ` L${last[0]},${last[1]}`;
  }
  function edgePath(a, b) {
    const s = out(a), t = inn(b);
    if (t.x <= s.x) return rounded([[s.x, s.y], [s.x + 30, s.y], [s.x + 30, pos._gutter], [t.x - 100, pos._gutter], [t.x - 100, t.y], [t.x, t.y]]);
    if (Math.abs(s.y - t.y) < 1) return `M${s.x},${s.y} L${t.x},${t.y}`;
    const d = Math.max(40, (t.x - s.x) / 2);
    return `M${s.x},${s.y} C${s.x + d},${s.y} ${t.x - d},${t.y} ${t.x},${t.y}`;
  }

  // ---------------------------------------------------------------- render
  function render() {
    layout();
    const last = data.nodes.filter((n) => n.lane === 'bottom').pop().id;
    let html = '';
    for (const n of data.nodes) {
      const p = pos[n.id], icon = ICONS[n.id] || ICONS[n.kind] || ICONS.action;
      const on = sel && sel.type === 'node' && sel.id === n.id;
      const off = n.step && !n.step.enabled;
      html += `<button type="button" class="wn ${n.kind}${off ? ' off' : ''}${n.id === last ? ' last' : ''}${data.running && n.kind !== 'noop' ? ' running' : ''}" data-id="${esc(n.id)}" aria-pressed="${on}" style="left:${p.x - 31}px;top:${p.y}px">
        <span class="tile"><svg viewBox="0 0 24 24" aria-hidden="true">${icon}</svg></span>
        <span class="name">${esc(n.label)}${off ? ' (off)' : ''}</span><span class="sub">${esc(n.sub)}</span>${n.badge ? `<span class="badge">${esc(n.badge)}</span>` : ''}</button>`;
    }
    const ids = data.nodes.filter((n) => n.lane === 'bottom').map((n) => n.id);
    const scan = ids.indexOf('scan');   // extra "after each manga" steps sit between Move files and Scan Kavita
    const adds = [
      { anchor: 'before_move', x: pos[ids[0]].x - 84, y: pos[ids[0]].y + T / 2 - 17 },
      { anchor: 'after_move', x: (pos[ids[scan - 1]].x + T + pos.scan.x) / 2 - 17, y: pos.scan.y + T / 2 - 17 },
      { anchor: 'after_run', x: pos[last].x + T + 26, y: pos[last].y + T / 2 - 17 },
    ];
    if (data.can_edit) {
      for (const a of adds) {
        const on = sel && sel.type === 'add' && sel.anchor === a.anchor;
        html += `<button type="button" class="wadd" data-anchor="${a.anchor}" aria-pressed="${on}" aria-label="Add a step: ${esc(data.anchors[a.anchor])}" title="Add a step: ${esc(data.anchors[a.anchor])}" style="left:${a.x}px;top:${a.y}px">+</button>`;
      }
    }
    nodesEl.innerHTML = html;

    const cls = data.running ? ' class="busy"' : '';
    let svg = '';
    for (const e of data.edges) {
      svg += `<path${cls} d="${edgePath(e.from, e.to)}"/>`;
      if (e.label) { const s = out(e.from), t = inn(e.to); svg += `<text x="${(s.x + t.x) / 2}" y="${(s.y + t.y) / 2 - 6}">${esc(e.label)}</text>`; }
    }
    svg += `<path${cls} d="M${pos[last].x + T},${pos[last].y + T / 2} L${pos[last].x + T + 26},${pos[last].y + T / 2}"/>`;
    edgesEl.innerHTML = svg;
    const xs = Object.values(pos).filter((p) => p.x !== undefined), maxX = Math.max(...xs.map((p) => p.x)) + 260, maxY = Math.max(...xs.map((p) => p.y)) + 200;
    edgesEl.setAttribute('width', maxX); edgesEl.setAttribute('height', maxY);
    world.dataset.w = maxX; world.dataset.h = maxY;
    statusLine();
    $('#wf-readonly').hidden = data.can_edit;
    $('#wf-reset').hidden = !(data.can_edit && data.overridden);
  }

  function statusLine() {
    const r = data.last_run;
    let t = data.running ? 'A run is in progress…' : 'No runs yet.';
    if (r && !data.running) {
      const when = new Date(r.finished_at || r.started_at).toLocaleString(undefined, { dateStyle: 'short', timeStyle: 'short' });
      t = r.status === 'error' ? `Last run failed ${when}: ${r.message}` : `Last run ${when}: ${r.message || 'ok'}`;
    }
    $('#wf-status').textContent = t;
    $('#wf-run').disabled = data.running;
  }

  // ----------------------------------------------------------- pan and zoom
  function apply() { world.style.transform = `translate(${view.x}px,${view.y}px) scale(${view.k})`; }
  function fit() {
    const w = +world.dataset.w, h = +world.dataset.h, r = view$.getBoundingClientRect();
    view.k = Math.max(0.35, Math.min(1, (r.width - 24) / w, (r.height - 24) / h));
    view.x = (r.width - w * view.k) / 2; view.y = Math.max(12, (r.height - h * view.k) / 2); apply();
  }
  function zoom(f, cx, cy) {
    const r = view$.getBoundingClientRect(); cx = cx ?? r.width / 2; cy = cy ?? r.height / 2;
    const k = Math.min(2, Math.max(0.3, view.k * f)), s = k / view.k;
    view.x = cx - (cx - view.x) * s; view.y = cy - (cy - view.y) * s; view.k = k; apply();
  }
  let drag = null;
  view$.addEventListener('pointerdown', (e) => {
    if (e.target.closest('.wn, .wadd')) return;
    drag = { x: e.clientX, y: e.clientY, vx: view.x, vy: view.y }; view$.classList.add('drag'); view$.setPointerCapture(e.pointerId);
  });
  view$.addEventListener('pointermove', (e) => { if (drag) { view.x = drag.vx + e.clientX - drag.x; view.y = drag.vy + e.clientY - drag.y; apply(); } });
  const endDrag = (e) => {
    // a click on the empty background (no drag) closes the panel
    if (drag && e.type === 'pointerup' && Math.abs(e.clientX - drag.x) + Math.abs(e.clientY - drag.y) < 4 && sel) { sel = null; render(); openPanel(); }
    drag = null; view$.classList.remove('drag');
  };
  view$.addEventListener('pointerup', endDrag); view$.addEventListener('pointercancel', endDrag);
  view$.addEventListener('wheel', (e) => {
    e.preventDefault();
    if (e.ctrlKey || e.metaKey) { const r = view$.getBoundingClientRect(); zoom(e.deltaY < 0 ? 1.12 : 1 / 1.12, e.clientX - r.left, e.clientY - r.top); }
    else { view.x -= e.deltaX; view.y -= e.deltaY; apply(); }
  }, { passive: false });
  view$.addEventListener('keydown', (e) => {
    const step = { ArrowLeft: [40, 0], ArrowRight: [-40, 0], ArrowUp: [0, 40], ArrowDown: [0, -40] }[e.key];
    if (step) { e.preventDefault(); view.x += step[0]; view.y += step[1]; apply(); }
    else if (e.key === '+' || e.key === '=') zoom(1.15); else if (e.key === '-') zoom(1 / 1.15); else if (e.key === '0') fit();
  });
  $('#wf-in').onclick = () => zoom(1.2); $('#wf-out').onclick = () => zoom(1 / 1.2); $('#wf-fit').onclick = fit;
  window.addEventListener('resize', fit);

  // ------------------------------------------------------------------ panel
  const field = (id, f, v, off) => f.type === 'bool'
    ? `<div class="sw"><input type="checkbox" id="${id}" ${v ? 'checked' : ''} ${off}><label for="${id}">${esc(f.label)}${f.hint ? `<span class="hint">${esc(f.hint)}</span>` : ''}</label></div>`
    : `<div class="field"><label for="${id}">${esc(f.label)}</label><input id="${id}" type="${f.type === 'int' ? 'number' : 'text'}" value="${esc(v)}" ${off} ${f.type === 'int' ? 'min="0"' : 'maxlength="500"'}>${f.hint ? `<span class="hint">${esc(f.hint)}</span>` : ''}</div>`;
  const head = (title, kind) => `<div class="ph"><div><h2>${esc(title)}</h2>${kind ? `<span class="pill">${esc(kind)}</span>` : ''}</div><button class="btn sm" type="button" data-p="close">Close</button></div>`;
  const read = (id, f) => { const el = $('#' + id); return f.type === 'bool' ? el.checked : f.type === 'int' ? Number(el.value) : el.value.trim(); };
  const err = (m) => { const el = $('#wf-err'); if (el) el.textContent = m || ''; };

  function openPanel() {
    if (!sel) { panel.hidden = true; return; }
    const off = data.can_edit ? '' : 'disabled';
    let h = '';
    if (sel.type === 'add') h = addPanel(off);
    else {
      const n = data.nodes.find((x) => x.id === sel.id);
      if (!n) { sel = null; panel.hidden = true; return; }
      h = n.step ? stepPanel(n, off) : n.library ? libPanel(n, off) : n.novel_library ? novelLibPanel(n) : corePanel(n, off);
    }
    panel.innerHTML = h; panel.hidden = false;
  }
  const libFields = [{ name: 'category', label: 'Suwayomi category (prefix match)', type: 'text' }, { name: 'label', label: 'Name shown on the dashboard', type: 'text' },
    { name: 'kavita_library_id', label: 'Kavita library id', type: 'int' }, { name: 'path', label: 'Destination folder (inside the container)', type: 'text' }];
  const libForm = (v, off) => libFields.map((f) => field('lf-' + f.name, f, v[f.name] ?? '', off)).join('');
  const readLib = () => Object.fromEntries(libFields.map((f) => [f.name, f.type === 'int' ? Number($('#lf-' + f.name).value) : $('#lf-' + f.name).value.trim()]));
  const libsNow = () => data.nodes.filter((n) => n.library).map((n) => n.library);

  function corePanel(n, off) {
    const fields = n.fields.map((f) => field('f-' + f.key, f, f.value, off)).join('');
    const read_ = n.id === 'read' ? `<p>Change the connection under <a href="${esc(W.settings)}">Settings</a>.</p>` : '';
    let extra = '';
    if (n.id === 'route') extra = `<hr><h2>Add a library</h2>${libForm({}, off)}${off ? '' : '<div class="acts"><button class="btn sig" type="button" data-p="addlib">Add library</button></div>'}`;
    return `${head(n.label, n.kind)}<p>${esc(DESC[n.id] || '')}</p>${read_}${fields}
      ${fields && !off ? '<div class="acts"><button class="btn sig" type="button" data-p="save">Save</button></div>' : ''}${extra}<p class="err" id="wf-err" role="alert"></p>`;
  }
  function novelLibPanel(n) {
    const l = n.novel_library, row = (k, v) => `<div class="field"><label>${esc(k)}</label><input type="text" value="${esc(v)}" disabled></div>`;
    return `${head(n.label, 'novel library')}<p>Epub files dropped as <code>&lt;input&gt;/&lt;Series&gt;/&lt;file&gt;.epub</code> are moved into this library folder and Kavita is scanned.${l.enabled ? '' : ' Light novels are turned off (novels.enabled in config.yml).'}</p>
      ${row('Input folder', l.input)}${row('Library folder', l.path)}${row('Kavita library id', l.kavita_library_id)}
      <p class="hint">Set in the novels section of config.yml.</p>`;
  }
  function libPanel(n, off) {
    return `${head(n.label, 'library')}<p>Manga whose Suwayomi category starts with this go to this Kavita library and folder.</p>${libForm(n.library, off)}
      ${off ? '' : '<div class="acts"><button class="btn sig" type="button" data-p="savelib">Save</button><button class="btn" type="button" data-p="dellib">Delete library</button></div>'}<p class="err" id="wf-err" role="alert"></p>`;
  }
  function stepFields(type, params, off) {
    return data.step_types[type].fields.map((f) => field('sf-' + f.name, { type: 'text', label: f.label + (f.required ? '' : ' (optional)') }, params[f.name] ?? '', off)).join('');
  }
  function stepPanel(n, off) {
    const s = n.step;
    return `${head(n.label, 'extra step · ' + data.anchors[s.anchor])}${stepFields(s.type, s.params, off)}
      <div class="sw"><input type="checkbox" id="sf-enabled" ${s.enabled ? 'checked' : ''} ${off}><label for="sf-enabled">Enabled</label></div>
      ${VARS[s.anchor] ? `<p class="vars">Available in texts: ${VARS[s.anchor]}</p>` : ''}
      ${off ? '' : '<div class="acts"><button class="btn sig" type="button" data-p="savestep">Save</button><button class="btn sm" type="button" data-p="up" aria-label="Move earlier">↑</button><button class="btn sm" type="button" data-p="down" aria-label="Move later">↓</button><button class="btn" type="button" data-p="delstep">Delete step</button></div>'}<p class="err" id="wf-err" role="alert"></p>`;
  }
  function addPanel(off) {
    const types = Object.entries(data.step_types).filter(([, t]) => t.anchors.includes(sel.anchor));
    sel.type_ = sel.type_ || types[0][0];
    return `${head('Add a step', data.anchors[sel.anchor])}<p>Runs at this point of every run. A failing step is logged and never stops a move.</p>
      <div class="types" role="group" aria-label="Step type">${types.map(([k, t]) => `<button type="button" data-p="type" data-type="${k}" aria-pressed="${k === sel.type_}"><b>${esc(t.label)}</b></button>`).join('')}</div>
      ${stepFields(sel.type_, {}, off)}${sel.type_ === 'command' ? '<p class="vars">The command runs without a shell, for 30 seconds at most. The manga details arrive as <code>MM_TITLE</code>, <code>MM_CATEGORY</code>, <code>MM_CHAPTERS</code>…</p>' : VARS[sel.anchor] ? `<p class="vars">Available in texts: ${VARS[sel.anchor]}</p>` : ''}
      <div class="acts"><button class="btn sig" type="button" data-p="addstep">Add step</button></div><p class="err" id="wf-err" role="alert"></p>`;
  }

  const stepsNow = () => data.nodes.filter((n) => n.step).map((n) => n.step);
  function readStep(type) {
    return Object.fromEntries(data.step_types[type].fields.map((f) => [f.name, $('#sf-' + f.name).value.trim()]));
  }
  async function commit(method, path, body, ok) {
    try { data = await api(method, path, body); render(); if (sel && sel.type === 'node' && !data.nodes.find((n) => n.id === sel.id)) sel = null; openPanel(); if (ok) toast(ok); return true; }
    catch (e) { err(e.message); return false; }
  }

  panel.addEventListener('click', async (e) => {
    const b = e.target.closest('[data-p]'); if (!b) return;
    const act = b.dataset.p, n = sel && sel.type === 'node' ? data.nodes.find((x) => x.id === sel.id) : null;
    if (act === 'close') { sel = null; render(); openPanel(); }
    else if (act === 'type') { sel.type_ = b.dataset.type; openPanel(); }
    else if (act === 'save') {
      const values = Object.fromEntries(n.fields.map((f) => [f.key, read('f-' + f.key, f)]));
      const res = await api('PUT', '/settings', { values }).catch((x) => { err(x.message); return null; });
      if (res) { data = res; render(); openPanel(); toast(res.restart_needed ? 'Saved. Restart Manga Manager to apply the notification switch.' : 'Saved. Used from the next run.'); }
    }
    else if (act === 'addlib') commit('PUT', '/libraries', { libraries: [...libsNow(), readLib()] }, 'Library added');
    else if (act === 'savelib') commit('PUT', '/libraries', { libraries: libsNow().map((l) => (l === n.library ? readLib() : l)) }, 'Saved. Used from the next run.');
    else if (act === 'dellib') { sel = null; if (!await commit('PUT', '/libraries', { libraries: libsNow().filter((l) => l !== n.library) }, 'Library deleted')) sel = { type: 'node', id: n.id }; }
    else if (act === 'savestep') commit('PUT', '/steps', { steps: stepsNow().map((s) => (s === n.step ? { ...s, params: readStep(s.type), enabled: $('#sf-enabled').checked } : s)) }, 'Saved');
    else if (act === 'delstep') { sel = null; commit('PUT', '/steps', { steps: stepsNow().filter((s) => s !== n.step) }, 'Step deleted'); }
    else if (act === 'up' || act === 'down') {
      const all = stepsNow(), i = all.indexOf(n.step), same = all.map((s, k) => [s, k]).filter(([s]) => s.anchor === n.step.anchor).map(([, k]) => k);
      const at = same.indexOf(i), to = same[at + (act === 'up' ? -1 : 1)];
      if (to !== undefined) { [all[i], all[to]] = [all[to], all[i]]; commit('PUT', '/steps', { steps: all }); }
    }
    else if (act === 'addstep') {
      const step = { type: sel.type_, anchor: sel.anchor, enabled: true, params: readStep(sel.type_) };
      const keep = sel; sel = null;
      if (!await commit('PUT', '/steps', { steps: [...stepsNow(), step] }, 'Step added')) { sel = keep; openPanel(); }
    }
  });

  // slide the diagram so the chosen node is not hidden behind the panel
  function reveal(x, y) {
    const r = view$.getBoundingClientRect(), side = window.innerWidth > 720;
    const sx = (x + T) * view.k + view.x, sy = (y + T) * view.k + view.y;
    if (side) { const free = r.width - Math.min(380, r.width) - 30; if (sx > free) view.x -= sx - free; }
    else { const free = r.height - panel.offsetHeight - 30; if (sy > free) view.y -= sy - free; }
    apply();
  }
  nodesEl.addEventListener('click', (e) => {
    const nb = e.target.closest('.wn'), ab = e.target.closest('.wadd');
    if (nb) sel = { type: 'node', id: nb.dataset.id }; else if (ab) sel = { type: 'add', anchor: ab.dataset.anchor }; else return;
    render(); openPanel();
    const at = nb ? pos[nb.dataset.id] : { x: ab.offsetLeft - T + 34, y: ab.offsetTop - T / 2 + 17 };
    reveal(at.x, at.y);
  });
  $('#wf-run').addEventListener('click', async () => {
    const res = await fetch(W.run, { method: 'POST' }).then((r) => r.json()).catch(() => null);
    toast(res?.message || 'Couldn’t start a run'); setTimeout(refresh, 1500);
  });
  $('#wf-reset').addEventListener('click', async () => {
    if (!confirm('Go back to the folders and settings in config.yml? Extra steps are kept.')) return;
    try { data = await api('POST', '/reset'); sel = null; render(); openPanel(); toast('Back to config.yml'); } catch (e) { toast(e.message); }
  });

  async function refresh(first) {
    try {
      const fresh = await api('GET', '');
      if (panel.hidden || first) { data = fresh; render(); if (first) fit(); }
      else { data.running = fresh.running; data.last_run = fresh.last_run; statusLine(); }
    } catch (e) { $('#wf-status').textContent = 'Can’t load the workflow: ' + e.message; }
  }
  refresh(true);
  timer = setInterval(() => { if (!document.hidden) refresh(); }, 8000);
})();
