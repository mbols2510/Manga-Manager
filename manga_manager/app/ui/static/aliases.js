// Aliases page. BLUR, MATURE and OFFICIAL_ONLY are set by aliases.html.
const $ = (s) => document.querySelector(s);
const store = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch {} },
};
function esc(s) { return String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
// same rule as app/categories.py: case-insensitive glob; a plain name also matches "<name>_..." / "<name> ..."
function catMatch(patterns, name) {
  const n = String(name || "").trim().toLowerCase();
  return !!n && patterns.some(raw => {
    const p = String(raw).trim().toLowerCase(); if (!p) return false;
    if (/[*?[]/.test(p)) return new RegExp("^" + p.replace(/[.+^${}()|\\]/g, "\\$&").replace(/\*/g, ".*").replace(/\?/g, ".") + "$").test(n);
    return n === p || (n.startsWith(p) && "_- .".includes(n[p.length]));
  });
}
function catClass(c) { return "cat-" + String(c).toLowerCase().replace(/[^a-z0-9]+/g, "-"); }

const csrfToken = () => { try { return JSON.parse(document.body.getAttribute("hx-headers"))["X-CSRF-Token"]; } catch { return ""; } };
const aliasForm = $("#alias-form"), aliasMsg = $("#alias-msg");
const aliasState = { editing: null, items: [], suggested: false, pending: null, suwa: [], kav: [], manga: [], similar: {}, cands: [], filter: "all", q: "", limit: 48 };
function aliasNote(text, kind = "") { aliasMsg.textContent = text; aliasMsg.className = "alias-msg" + (kind ? " " + kind : ""); }
const RANKS = ["Normal", "Official", "Uncensored", "Official uncensored"];
const detectRank = (t) => (/\bofficial\b/i.test(t) ? 1 : 0) + (/\buncensored\b/i.test(t) ? 2 : 0);
const looseKey = (t) => t.replace(/\([^()]*\)|\[[^\]]*\]|\{[^}]*\}/g, " ").normalize("NFKD").toLowerCase().replace(/[^a-z0-9]+/g, "");

// A searchable dropdown over an input: type to filter, arrows and Enter to pick, the chevron shows the whole list.
function combo(input, items, onPick) {
  const wrap = input.closest(".combo"), list = wrap.querySelector(".combo-list"), btn = wrap.querySelector(".combo-btn");
  let shown = [], active = -1;
  const setActive = (i) => {
    active = i;
    list.querySelectorAll("[role=option]").forEach((li, n) => li.setAttribute("aria-selected", n === i ? "true" : "false"));
    if (i >= 0) { input.setAttribute("aria-activedescendant", `${list.id}-${i}`); list.children[i].scrollIntoView({ block: "nearest" }); }
    else input.removeAttribute("aria-activedescendant");
  };
  const close = () => { list.hidden = true; input.setAttribute("aria-expanded", "false"); setActive(-1); };
  const open = (all) => {
    const q = all ? "" : input.value.trim().toLowerCase();
    const pool = items();
    const hits = pool.filter(x => !q || x.toLowerCase().includes(q));
    shown = hits.slice(0, 80);
    const tag = (x) => { const r = detectRank(x); return r ? `<span class="tag">${RANKS[r].toLowerCase()}</span>` : ""; };
    list.innerHTML = shown.map((x, i) => `<li role="option" id="${list.id}-${i}" data-i="${i}" aria-selected="false"><span>${esc(x)}</span>${tag(x)}</li>`).join("")
      + (hits.length > shown.length ? `<li class="none">${hits.length - shown.length} more, keep typing to narrow it down</li>` : "")
      || (pool.length ? `<li class="none">No match. Your own text is used as typed.</li>` : `<li class="none">Titles are still loading, or the connection isn’t set up. You can type a name.</li>`);
    list.hidden = false; input.setAttribute("aria-expanded", "true"); setActive(-1);
  };
  const pick = (i) => { input.value = shown[i]; close(); onPick && onPick(shown[i]); };
  input.addEventListener("input", () => open(false));
  input.addEventListener("focus", () => { if (input.value === "") open(true); });
  btn.addEventListener("click", () => { if (list.hidden) { open(true); input.focus(); } else close(); });
  list.addEventListener("mousedown", (e) => { e.preventDefault(); const li = e.target.closest("[data-i]"); if (li) pick(Number(li.dataset.i)); });
  input.addEventListener("blur", () => setTimeout(close, 100));
  input.addEventListener("keydown", (e) => {
    const isOpen = !list.hidden;
    if (e.key === "ArrowDown") { e.preventDefault(); if (!isOpen) open(input.value === ""); else setActive(Math.min(active + 1, shown.length - 1)); }
    else if (e.key === "ArrowUp" && isOpen) { e.preventDefault(); setActive(Math.max(active - 1, 0)); }
    else if (e.key === "Enter" && isOpen && active >= 0) { e.preventDefault(); pick(active); }
    else if (e.key === "Escape" && isOpen) { e.preventDefault(); e.stopPropagation(); close(); }
  });
}

function aliasReset() {
  aliasState.editing = null; aliasState.editingWatch = false; aliasForm.reset();
  $("#alias-save").textContent = "Add alias"; $("#alias-cancel").hidden = true;
  showCands([], false);
}
function confirmBox(p) {
  if (p.kind === "delete") return `<div class="confirm" role="group" aria-label="Confirm delete"><span>Delete the alias for “${esc(p.title)}”?</span>
      <div class="acts"><button class="btn sm" type="button" data-act="del-go">Delete alias</button><button class="btn sm" type="button" data-act="cancel">Cancel</button></div></div>`;
  const total = p.plan.moves.reduce((n, m) => n + m.files, 0), repl = p.plan.moves.reduce((n, m) => n + m.replaced, 0);
  return `<div class="confirm" role="group" aria-label="Confirm moving chapters"><span>${esc(p.plan.message)}</span>
      <span class="sub">${p.plan.moves.map(m => `${esc(m.from)} → ${esc(m.to)}: ${m.files} file(s)`).join(" · ")}${repl ? ` · ${repl} replace an existing file` : ""} · Kavita is rescanned afterwards</span>
      <div class="acts"><button class="btn sig sm" type="button" data-act="move-go">Move ${total} file${total === 1 ? "" : "s"} and rescan</button><button class="btn sm" type="button" data-act="cancel">Cancel</button></div></div>`;
}
// #9: one card per manga. Status: "done" (aliased with a Kavita source, or matched by name), "missing-source"
// (alias without a Kavita series yet) or "missing-alias" (no alias and no Kavita series with the same name).
const STATUS = {
  "done": ["Aliased", "M5 12l5 5 9-10"],
  "matched": ["Matched by name", "M5 12l5 5 9-10"],
  "missing-source": ["Missing Kavita source", "M12 8v5M12 17h.01"],
  "no-official": ["No official yet", "M12 7v5l3 2"],
  "hidden": ["Hidden", "M4 4l16 16M10 6.2A9 9 0 0 1 21 12a9 9 0 0 1-2.5 3.2M6.5 8.4A9 9 0 0 0 3 12a9 9 0 0 0 9 6 9 9 0 0 0 3-.5"],
  "missing-alias": ["No alias", "M12 5v14M5 12h14"],
};
function aliasEntries() {
  const meta = new Map(aliasState.manga.map(m => [m.title.toLowerCase(), m]));
  const kavKeys = new Set(aliasState.kav.map(looseKey));
  const taken = new Set(aliasState.items.map(a => a.suwayomi_title.toLowerCase()));
  const stOf = (a) => a.watch ? "no-official" : a.pending ? "missing-source" : "done";
  const out = aliasState.items.map((a, i) => ({ st: stOf(a), badge: stOf(a),
    title: a.suwayomi_title, kav: a.kavita_name, a, i, m: meta.get(a.suwayomi_title.toLowerCase()) }));
  for (const m of aliasState.manga) {
    if (taken.has(m.title.toLowerCase())) continue;
    if (OFFICIAL_ONLY && !m.official) continue;
    const k = looseKey(m.title), matched = !!k && kavKeys.has(k);
    out.push({ st: matched ? "done" : "missing-alias", badge: matched ? "matched" : "missing-alias", title: m.title, kav: "", a: null, i: -1, m });
  }
  const metaBy = new Map(aliasState.manga.map(m => [m.title.toLowerCase(), m]));
  for (const t of aliasState.hidden || []) out.push({ st: "hidden", badge: "hidden", title: t, kav: "", a: null, i: -1, m: metaBy.get(t.toLowerCase()) });
  return out;
}
function aliasCard(e, canEdit) {
  const { a, m } = e, cat = String(m?.category || "");
  const blurred = !!m && catMatch(BLUR, cat) && !$("#areveal")?.checked;
  const mature = catMatch(MATURE, cat);
  const img = m ? `<img src="/thumb/${encodeURIComponent(m.id)}.png" alt="" loading="lazy" decoding="async" onerror="this.remove()">` : "";
  const cover = `<div class="cover${blurred ? " blurred" : ""}" data-blur="${blurred ? 1 : 0}" aria-label="${esc(e.title)}">
      <span class="plate" aria-hidden="true"><span>${esc(e.title)}</span></span>${img}
      ${mature ? `<span class="age" title="${esc(cat)}: 18+">18+</span>` : ""}
      ${blurred ? '<button class="veil" type="button">Tap to show cover</button>' : ""}</div>`;
  const [label, icon] = STATUS[e.badge];
  const badge = `<span class="status-badge st-${e.st === "done" ? "done" : e.badge}"><svg class="i" viewBox="0 0 24 24"><path d="${icon}"/></svg>${label}</span>`;
  let line = "", tags = "", actions = "", confirm = "";
  if (a) {
    const fromCfg = a.source === "config", eff = a.rank || a.rank_auto || 0, i = e.i;
    line = a.watch ? `<p class="to">No official or uncensored version set. Still processed as normal.</p>`
      : a.pending ? `<p class="to pend">Kavita source needed. Nothing is moved until you set it.</p>${(aliasState.similar[a.suwayomi_title] || [])[0] ? `<p class="to sugg">Looks like <b>${esc(aliasState.similar[a.suwayomi_title][0].name)}</b> in Kavita${aliasState.similar[a.suwayomi_title][0].library ? ` (${esc(aliasState.similar[a.suwayomi_title][0].library)})` : ""}</p>` : ""}` : `<p class="to"><span aria-hidden="true">→</span> ${esc(a.kavita_name)}</p>`;
    if (fromCfg) tags += `<span class="src" title="Set in config.yml">config.yml</span>`;
    if (a.overridden) tags += `<span class="src" title="An alias added on the dashboard replaces this one">replaced</span>`;
    if (eff) tags += `<span class="src rank" title="Chapters from this source replace the same chapter from a lower-ranked source">${RANKS[eff]}${a.rank ? "" : " (from the name)"}</span>`;
    const move = `<button class="btn sm" type="button" data-act="move" data-i="${i}" title="Move chapters filed under the Suwayomi name into the Kavita series">Move chapters</button>`;
    const prev = eff ? `<button class="btn sm" type="button" data-act="preview" data-i="${i}" title="Show what would be replaced by the chapters waiting in Suwayomi">Preview</button>` : "";
    if (canEdit) {
      if (a.watch) actions = `<button class="btn sig sm" type="button" data-act="edit" data-i="${i}">Set official version</button><button class="btn sm" type="button" data-act="hide" data-i="${i}" title="Hide this manga from the list, for example when it already is an official version">Hide</button>`;
      else if (a.pending) actions = `<button class="btn sig sm" type="button" data-act="edit" data-i="${i}">Set Kavita source</button><button class="btn sm" type="button" data-act="del" data-i="${i}">Delete</button>`;
      else if (fromCfg) actions = a.overridden ? "" : `<button class="btn sm" type="button" data-act="edit" data-i="${i}">Change</button>${move}${prev}`;
      else actions = `<button class="btn sm" type="button" data-act="edit" data-i="${i}">Edit</button>${move}${prev}<button class="btn sm" type="button" data-act="del" data-i="${i}">Delete</button>`;
    }
    if (aliasState.pending && aliasState.pending.i === i) confirm = confirmBox(aliasState.pending);
  } else if (e.st === "hidden") {
    line = `<p class="to">Hidden from the No official yet list.</p>`;
    if (canEdit) actions = `<button class="btn sm" type="button" data-act="unhide" data-title="${esc(e.title)}">Show in the list again</button>`;
  } else {
    line = `<p class="to">${e.badge === "matched" ? "Same name in Kavita, no alias needed." : "Not in Kavita under this name."}</p>`;
    if (canEdit) actions = `<button class="btn sm" type="button" data-act="add" data-title="${esc(e.title)}">Add alias</button>`;
  }
  return `<li class="acard ${catClass(cat)} st-${e.st}${a?.overridden ? " overridden" : ""}${confirm ? " wide" : ""}">
    ${cover}
    <div class="abody"><h3>${esc(e.title)}</h3>${badge}${line}${tags ? `<div class="tags">${tags}</div>` : ""}
    ${confirm || (actions ? `<div class="acts">${actions}</div>` : "")}</div></li>`;
}
function aliasRender(data) {
  if (data) { aliasState.items = data.items; aliasState.hidden = data.hidden || []; }
  const canEdit = data ? data.can_edit : aliasState.canEdit;
  aliasState.canEdit = canEdit;
  aliasForm.hidden = !canEdit; $("#alias-readonly").hidden = canEdit;
  const entries = aliasEntries();
  const visible = entries.filter(e => e.st !== "hidden");
  const counts = { all: visible.length, hidden: 0, "no-official": 0, "missing-alias": 0, "missing-source": 0, done: 0 };
  entries.forEach(e => counts[e.st]++);
  document.querySelectorAll("#alias-tabs [data-filter]").forEach(b => {
    b.setAttribute("aria-pressed", String(b.dataset.filter === aliasState.filter));
    b.querySelector("b").textContent = counts[b.dataset.filter];
  });
  const q = aliasState.q.trim().toLowerCase();
  const hits = (aliasState.filter === "all" ? visible : entries.filter(e => e.st === aliasState.filter)).filter(e =>
    (!q || `${e.title} ${e.kav} ${e.m?.category || ""}`.toLowerCase().includes(q)));
  const shown = hits.slice(0, aliasState.limit);
  const none = !visible.length
    ? `No aliases yet. Most manga don't need one: Manga Manager already matches names that differ only in spelling, punctuation or tags like “(Official)”.`
    : `Nothing matches. Clear the search or pick another filter.`;
  $("#alias-rows").innerHTML = shown.map(e => aliasCard(e, canEdit)).join("") || `<li class="alias-empty">${none}</li>`;
  const more = $("#alias-more");
  more.hidden = hits.length <= shown.length;
  more.textContent = `Show more (${hits.length - shown.length} left)`;
}
async function aliasCall(url, body) {
  const res = await fetch(url, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken() }, body: JSON.stringify(body) });
  if (res.status === 401) { location.href = "/login?next=/aliases"; throw new Error("login required"); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}
function showSync() {
  const el = $("#alias-sync"), y = aliasState.sync;
  if (!el || !y || !OFFICIAL_ONLY) return;
  const bits = [];
  if (y.error) bits.push(`<strong class="bad">Tracking failed: ${esc(y.error)}</strong>`);
  else {
    bits.push(`Tracking Suwayomi categories <b>${esc([y.official, ...(y.watch || [])].filter(Boolean).join(", ") || "none")}</b> (change them under Settings > Official versions).`);
    if (y.added?.length) bits.push(`Just added ${y.added.length}.`);
    if (y.unmatched?.length) bits.push(`<strong class="bad">No Suwayomi category is named ${esc(y.unmatched.join(", "))}.</strong> Suwayomi has: ${esc((y.categories || []).join(", ") || "no categories")}.`);
  }
  el.innerHTML = bits.join(" "); el.hidden = false;
}
async function aliasSuggest() {
  if (aliasState.suggested) return;
  aliasState.suggested = true;
  try {
    const s = await aliasCall("/aliases/suggestions");
    aliasState.suwa = s.suwayomi || []; aliasState.kav = s.kavita || []; aliasState.manga = s.manga || [];
    aliasState.similar = s.similar || {}; aliasState.sync = s.sync || null; showSync();
    aliasRender(await aliasCall("/aliases/data"));   // the lookup may have added aliases for new official manga
  } catch { aliasState.suggested = false; }
}
// Similar Kavita series for a Suwayomi title: decorations like (Official) / (Uncensored) are ignored by the server.
const kavBox = $("#kav-suggest");
function showCands(cands, prefill) {
  aliasState.cands = cands;
  const kav = $("#alias-kav");
  kavBox.hidden = !cands.length;
  kavBox.innerHTML = cands.length ? `<span class="hint">Looks like:</span> ` + cands.map((c, i) =>
    `<button type="button" class="ch" data-cand="${i}" title="${esc(c.library || "")}">${esc(c.name)}${c.library ? ` <small>${esc(c.library)}</small>` : ""} <b>${Math.round(c.score * 100)}%</b></button>`).join(" ") : "";
  if (prefill && !kav.value && cands[0]?.best) kav.value = cands[0].name;
}
let candSeq = 0;
async function suggestFor(title, prefill = true) {
  const t = String(title || "").trim(), seq = ++candSeq;
  if (!t) return showCands([], false);
  const known = aliasState.similar[t];
  const items = known || (await aliasCall("/aliases/similar?title=" + encodeURIComponent(t)).catch(() => ({ items: [] }))).items;
  if (seq === candSeq) showCands(items || [], prefill);
}
kavBox.addEventListener("click", (e) => {
  const b = e.target.closest("[data-cand]"); if (!b) return;
  $("#alias-kav").value = aliasState.cands[Number(b.dataset.cand)].name; $("#alias-kav").focus();
});
$("#alias-suwa").addEventListener("change", () => { if (!aliasState.editingWatch) suggestFor($("#alias-suwa").value); });
async function openAliases(prefill) {
  aliasNote("Loading…"); aliasReset(); aliasState.pending = null; aliasState.suggested = false;   // live lookup on every visit
  try {
    aliasRender(await aliasCall("/aliases/data")); aliasNote("");
    await aliasSuggest();
    if (prefill && !aliasForm.hidden) {   // "Add alias" from the dashboard: ?add=<Suwayomi title>
      $("#alias-suwa").value = prefill; $("#alias-rank").value = String(detectRank(prefill));
      const k = looseKey(prefill), m = k && aliasState.kav.find(x => looseKey(x) === k); if (m) $("#alias-kav").value = m;
      suggestFor(prefill);
      $("#alias-kav").focus({ preventScroll: true });
    }
  } catch (e) { aliasNote("Couldn’t load the aliases: " + e.message, "error"); }
}
combo($("#alias-suwa"), () => aliasState.suwa, (title) => {
  // choosing a Suwayomi title fills in the matching Kavita series (ignoring tags like "(Official)") and the source type
  const kav = $("#alias-kav");
  if (!kav.value) { const k = looseKey(title); const m = k && aliasState.kav.find(x => looseKey(x) === k); if (m) kav.value = m; }
  if ($("#alias-rank").value === "0") $("#alias-rank").value = String(detectRank(title));
  kav.focus();
});
// candidates (most alike first) come before the plain alphabetical list
combo($("#alias-kav"), () => {
  const first = aliasState.cands.map(c => c.name);
  return [...first, ...aliasState.kav.filter(n => !first.includes(n))];
});
$("#alias-search").addEventListener("input", (e) => { aliasState.q = e.target.value; aliasState.limit = 48; aliasRender(); });
$("#alias-tabs").addEventListener("click", (e) => {
  const b = e.target.closest("[data-filter]"); if (!b) return;
  aliasState.filter = b.dataset.filter; aliasState.limit = 48; aliasRender();
});
$("#alias-more").addEventListener("click", () => { aliasState.limit += 48; aliasRender(); });
$("#alias-cancel").addEventListener("click", () => { aliasReset(); aliasNote(""); });
aliasForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = { suwayomi_title: $("#alias-suwa").value, kavita_name: $("#alias-kav").value, rank: Number($("#alias-rank").value) };
  if (aliasState.editing) body.previous = aliasState.editing;
  try {
    aliasState.pending = null;
    aliasRender(await aliasCall("/aliases/save", body));
    aliasNote(`Saved: “${body.suwayomi_title.trim()}” → “${body.kavita_name.trim()}”. Used from the next run.`, "ok");
    aliasReset(); $("#alias-suwa").focus();
  } catch (err) { aliasNote(err.message, "error"); }
});
$("#alias-rows").addEventListener("click", async (e) => {
  const veil = e.target.closest(".veil");
  if (veil) { veil.closest(".cover").classList.remove("blurred"); veil.remove(); return; }
  const btn = e.target.closest("button[data-act]"); if (!btn) return;
  const act = btn.dataset.act;
  if (act === "add") {
    const title = btn.dataset.title;
    aliasReset(); $("#alias-suwa").value = title; $("#alias-rank").value = String(detectRank(title));
    const k = looseKey(title), m = k && aliasState.kav.find(x => looseKey(x) === k); if (m) $("#alias-kav").value = m;
    suggestFor(title);
    aliasForm.scrollIntoView({ block: "start", behavior: "smooth" }); $("#alias-kav").focus({ preventScroll: true }); return;
  }
  const a = aliasState.items[Number(btn.dataset.i)] || (aliasState.pending && aliasState.items[aliasState.pending.i]);
  if (act === "cancel") { aliasState.pending = null; aliasRender(); aliasNote(""); return; }
  if (act === "edit") {
    if (!a) return;
    // Every Edit starts from a clean form: what the previous Edit left (watch mode, suggestions, a pending confirm)
    // must not leak into this one.
    aliasReset(); aliasState.pending = null; aliasRender(); aliasNote("");
    // Changing a config.yml alias adds one here that replaces it; config.yml itself is never edited.
    if (a.watch) {
      // "No official yet": this manga is the regular version, so it goes in the Kavita field. The official
      // version's Suwayomi title is what the person fills in. Saving replaces the watch entry.
      aliasState.editing = a.suwayomi_title; aliasState.editingWatch = true;
      $("#alias-suwa").value = ""; $("#alias-kav").value = a.suwayomi_title; $("#alias-rank").value = "0";   // picking the official title sets the source type
      $("#alias-save").textContent = "Save"; $("#alias-cancel").hidden = false; showCands([], false);
      aliasNote(`Pick the official Suwayomi title for “${a.suwayomi_title}”. The regular one is already filled in as the Kavita series.`);
      aliasForm.scrollIntoView({ block: "start", behavior: "smooth" }); $("#alias-suwa").focus({ preventScroll: true }); return;
    }
    aliasState.editing = a.source === "dashboard" ? a.suwayomi_title : null;
    $("#alias-suwa").value = a.suwayomi_title; $("#alias-kav").value = a.kavita_name; $("#alias-rank").value = String(a.rank || 0);
    $("#alias-save").textContent = "Save"; $("#alias-cancel").hidden = false;
    if (a.pending) suggestFor(a.suwayomi_title);       // "Set Kavita source": suggest the series it probably is
    else showCands([], false);
    aliasNote(a.source === "config" ? "This saves a dashboard alias that replaces the one in config.yml." : "");
    aliasForm.scrollIntoView({ block: "start", behavior: "smooth" }); $("#alias-kav").focus({ preventScroll: true }); return;
  }
  if (act === "hide" || act === "unhide") {
    const title = act === "hide" ? a.suwayomi_title : btn.dataset.title;
    btn.disabled = true;
    try {
      aliasState.pending = null; aliasRender(await aliasCall(`/aliases/${act}`, { suwayomi_title: title }));
      aliasNote(act === "hide" ? `Hid “${title}”. It stays under the Hidden tab.` : `“${title}” is back in the list.`, "ok");
      if (act === "unhide") { aliasState.suggested = false; aliasSuggest(); }   // adds it again right away
    } catch (err) { aliasNote(err.message, "error"); btn.disabled = false; }
    return;
  }
  if (act === "del") { aliasState.pending = { kind: "delete", i: Number(btn.dataset.i), title: a.suwayomi_title }; aliasRender(); return; }
  if (act === "del-go") {
    try { aliasState.pending = null; aliasRender(await aliasCall("/aliases/delete", { suwayomi_title: a.suwayomi_title }));
          aliasNote(`Deleted the alias for “${a.suwayomi_title}”.`, "ok"); aliasReset(); }
    catch (err) { aliasNote(err.message, "error"); }
    return;
  }
  if (act === "preview") {
    btn.disabled = true; aliasNote("Checking the waiting downloads…");
    try {
      const r = await aliasCall("/aliases/preferred-preview", { suwayomi_title: a.suwayomi_title });
      const detail = r.folders.map(f => `${f.folder}: ${f.files} file(s), ${f.replace} would replace${f.replace_chapters.length ? " (ch. " + f.replace_chapters.slice(0, 12).join(", ") + (f.replace_chapters.length > 12 ? "…" : "") + ")" : ""}${f.drop ? `, ${f.drop} dropped (already from a better source)` : ""}${f.flagged ? `, ${f.flagged} kept as duplicate (page count)` : ""}`).join(" · ");
      aliasNote(`${r.message}${detail ? " " + detail : ""}`);
    } catch (err) { aliasNote(err.message, "error"); }
    btn.disabled = false; return;
  }
  if (act === "move") {
    // #16: preview first, then an inline confirmation; nobody has to put files back into the Suwayomi folder by hand
    btn.disabled = true; aliasNote("Looking for chapters to move…");
    try {
      const plan = await aliasCall("/aliases/reprocess", { suwayomi_title: a.suwayomi_title });
      if (!plan.moves.length) { aliasNote(plan.message); btn.disabled = false; }
      else { aliasNote(""); aliasState.pending = { kind: "move", i: Number(btn.dataset.i), title: a.suwayomi_title, plan }; aliasRender(); }
    } catch (err) { aliasNote(err.message, "error"); btn.disabled = false; }
    return;
  }
  if (act === "move-go") {
    const title = a.suwayomi_title; btn.disabled = true; aliasNote("Moving…");
    try { const r = await aliasCall("/aliases/reprocess", { suwayomi_title: title, apply: true }); aliasState.pending = null; aliasRender(); aliasNote(r.message, "ok"); }
    catch (err) { aliasNote(err.message, "error"); btn.disabled = false; }
  }
});


const reveal = $("#areveal");
if (reveal) {
  reveal.checked = store.get("mm-reveal") === "1";
  reveal.addEventListener("change", () => { store.set("mm-reveal", reveal.checked ? "1" : "0"); aliasRender(); });
}
openAliases(new URLSearchParams(location.search).get("add") || "");
