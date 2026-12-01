(() => {
  const API = window.MISS_API;
  const $ = (sel) => document.querySelector(sel);
  const label = ([a, b]) => (a === b ? `Chapter ${a}` : `Chapters ${a}–${b}`);
  const fmtRel = (iso) => {
    if (!iso) return 'never';
    const mins = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
    if (mins < 1) return 'just now';
    if (mins < 60) return `${mins}m ago`;
    const h = Math.round(mins / 60); if (h < 24) return `${h}h ago`;
    return `${Math.round(h / 24)}d ago`;
  };

  let toastTimer;
  function toast(msg) {
    const t = $('#toast'); t.textContent = msg; t.classList.remove('hidden');
    clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.add('hidden'), 3200);
  }
  async function api(path, method = 'GET') {
    const res = await fetch(API + path, { method });
    if (!res.ok) {
      let msg = res.statusText;
      try { msg = (await res.json()).error || msg; } catch (e) {}
      throw new Error(msg);
    }
    return res.json();
  }

  let data = { series: [] }, view = 'open', timer = null, pollUntil = 0, current = null;

  function render() {
    const open = data.series.filter((s) => !s.ignored), ignored = data.series.filter((s) => s.ignored);
    $('#open-count').textContent = open.length ? `(${open.length})` : '';
    $('#ignored-count').textContent = ignored.length ? `(${ignored.length})` : '';
    const parts = [data.running ? 'Checking Kavita…' : `Last check ${fmtRel(data.checked)}`, `every ${data.interval_hours} h`];
    if (data.error) parts.push(`⚠ ${data.error}`);
    $('#status').textContent = parts.join(' · ');

    const rows = view === 'open' ? open : ignored;
    const empty = $('#empty-state');
    empty.classList.toggle('hidden', rows.length > 0 || !data.checked);
    empty.querySelector('h2').textContent = view === 'open' ? 'All complete' : 'Nothing ignored';
    empty.querySelector('p').textContent = view === 'open' ? 'No series with missing chapters.' : 'Series you ignore are listed here.';

    const grid = $('#series-grid'), existing = new Map([...grid.children].map((c) => [Number(c.dataset.seriesId), c]));
    for (const s of rows) {
      let card = existing.get(s.id);
      if (!card) {
        card = document.createElement('button');
        card.type = 'button'; card.className = 'dc-card'; card.dataset.seriesId = s.id;
        card.innerHTML = `<div class="dc-cover"><img alt="" data-cover-src="${API}/cover/${s.id}"><span class="dc-count"></span></div><span class="dc-name"></span>`;
        grid.appendChild(card);
      }
      existing.delete(s.id);
      card.querySelector('.dc-count').textContent = `${s.count} missing`;
      card.querySelector('.dc-name').textContent = s.name;
      card.onclick = () => openSeries(s);
    }
    existing.forEach((card) => card.remove());
  }

  async function load() {
    try { data = await api('/status'); render(); }
    catch (e) { $('#status').textContent = 'Could not reach the backend'; return; }
    clearTimeout(timer);
    // keep polling while a check runs, and for a few seconds after a click (the job may not have started yet)
    if (data.running || Date.now() < pollUntil) timer = setTimeout(load, 2000);
  }

  const panel = $('#series-panel');
  function openSeries(s) {
    current = s;
    $('#series-title').textContent = s.name;
    const body = $('#series-body'); body.innerHTML = '';
    const note = document.createElement('p'); note.className = 'dc-note';
    note.textContent = `${s.count} chapter${s.count === 1 ? '' : 's'} missing between its first and last chapter.`;
    const list = document.createElement('ul'); list.className = 'mc-ranges';
    for (const r of s.missing) { const li = document.createElement('li'); li.textContent = label(r); list.append(li); }
    body.append(note, list);
    $('#series-toggle').textContent = s.ignored ? 'Restore to the list' : 'Ignore this series';
    panel.showModal();
  }
  const closePanel = () => { if (panel.open) panel.close(); };
  $('#series-close').onclick = closePanel;
  panel.addEventListener('click', (e) => { if (e.target === panel) closePanel(); });
  $('#series-toggle').onclick = async () => {
    const s = current;
    try {
      await api(`/ignore/${s.id}`, s.ignored ? 'DELETE' : 'POST');
      closePanel(); toast(s.ignored ? `Restored ${s.name}` : `Ignored ${s.name}`); load();
    } catch (e) { toast(e.message); }
  };

  document.querySelectorAll('[data-view]').forEach((b) => (b.onclick = () => {
    view = b.dataset.view;
    document.querySelectorAll('[data-view]').forEach((x) => x.setAttribute('aria-pressed', x === b));
    render();
  }));
  $('#check').onclick = async () => {
    try {
      const { started } = await api('/check', 'POST');
      if (!started) toast('A check is already running');
      pollUntil = Date.now() + 15000;
      await load();
    } catch (e) { toast(`Could not start the check: ${e.message}`); }
  };
  load();
})();
