// Small helpers for the tool pages (CBZ editor, Combine, Collections). No framework.
(() => {
  document.addEventListener("change", e => {
    const all = e.target.closest("[data-select-all]");
    if (all) {
      document.querySelectorAll(all.dataset.selectAll + " input[type=checkbox][name]").forEach(c => { c.checked = all.checked; });
      return;
    }
    const sel = e.target.closest("[data-op-type]");
    if (sel) syncOp(sel.closest("[data-op]"));
  });
  function syncOp(op) {
    const type = op.querySelector("[data-op-type]").value;
    op.querySelectorAll("[data-for]").forEach(el => { el.hidden = el.dataset.for !== type; });
  }
  document.addEventListener("click", e => {
    const add = e.target.closest("[data-add-op]");
    if (!add) return;
    const host = document.querySelector(add.dataset.addOp);
    const tpl = document.getElementById(add.dataset.template);
    const next = host.querySelectorAll("[data-op]").length;
    const wrap = document.createElement("div");
    wrap.innerHTML = tpl.innerHTML.replaceAll("__i__", String(next));
    const op = wrap.firstElementChild;
    host.append(op);
    syncOp(op);
    if (window.htmx) htmx.process(op);
  });
  const sync = () => document.querySelectorAll("[data-op]").forEach(syncOp);
  document.body.addEventListener("htmx:afterSwap", sync);
  document.addEventListener("DOMContentLoaded", sync);
})();

// Moving the actual checkboxes keeps their form submission order in sync with the reading order.
(() => {
  const picker = "[data-combine-picker]";
  const output = document.getElementById("m-card");
  if (!output) return;

  function sync(form) {
    const available = form.querySelector("[data-combine-available]");
    const selected = form.querySelector("[data-combine-selected]");
    const rows = [...selected.children];
    form.querySelector("[data-combine-count]").textContent = `${rows.length} selected`;
    form.querySelector("[data-combine-empty]").hidden = rows.length > 0;
    form.querySelector("[data-combine-available-empty]").hidden = available.children.length > 0;
    form.querySelector("[data-combine-preview]").disabled = rows.length < 2;
    rows.forEach((row, index) => {
      row.querySelector('[data-move="up"]').setAttribute("aria-disabled", String(index === 0));
      row.querySelector('[data-move="down"]').setAttribute("aria-disabled", String(index === rows.length - 1));
    });
  }

  function clearPreview(form) {
    if (form && window.htmx) htmx.trigger(form, "htmx:abort");
    output.replaceChildren();
  }

  document.addEventListener("change", event => {
    const form = event.target.closest(picker);
    if (event.target.matches("#m-lib, #m-rel")) {
      clearPreview(document.querySelector(picker));
      document.getElementById("m-files").replaceChildren();
      if (event.target.id === "m-lib") document.getElementById("m-folders").replaceChildren();
      return;
    }
    if (!form || event.target.name !== "files") return;
    const row = event.target.closest("[data-file-row]");
    const available = form.querySelector("[data-combine-available]");
    const selected = form.querySelector("[data-combine-selected]");
    const hadFocus = document.activeElement === event.target;
    const neighbor = row.nextElementSibling || row.previousElementSibling;
    row.querySelector(".pick-move").hidden = !event.target.checked;
    if (event.target.checked) {
      selected.append(row);
    } else {
      const next = [...available.children].find(file => Number(file.dataset.fileRow) > Number(row.dataset.fileRow));
      available.insertBefore(row, next || null);
    }
    clearPreview(form);
    sync(form);
    if (hadFocus) (neighbor?.querySelector("input") || event.target).focus({preventScroll: true});
  }, true);

  document.addEventListener("input", event => {
    if (event.target.matches("#m-dest, #m-num")) {
      const form = event.target.closest(picker);
      clearPreview(form);
      sync(form);
    }
  });

  document.addEventListener("click", event => {
    const button = event.target.closest("[data-move]");
    if (!button || button.getAttribute("aria-disabled") === "true") return;
    const form = button.closest(picker);
    const row = button.closest("[data-file-row]");
    const list = row.parentElement;
    if (button.dataset.move === "up") list.insertBefore(row, row.previousElementSibling);
    else list.insertBefore(row.nextElementSibling, row);
    clearPreview(form);
    sync(form);
    button.focus();
    const position = [...list.children].indexOf(row) + 1;
    form.querySelector("[data-combine-announcement]").textContent =
      `${row.querySelector("input").value} is now part ${position} of ${list.children.length}.`;
  });

  document.body.addEventListener("htmx:afterSwap", event => {
    if (event.detail.target?.id !== "m-files") return;
    const form = event.detail.target.querySelector(picker);
    if (!form) return;
    form.querySelector("[data-combine-queue]").hidden = false;
    sync(form);
  });
})();

// Combine series: volume inputs follow their checkbox, the cover choice is either an upload or a radio, and the
// preview button waits for two picked series. Everything on the server is re-checked; this only saves clicks.
(() => {
  const form = () => document.querySelector("[data-series-form]");
  const picked = f => [...f.querySelectorAll("input[name=rel]:checked")];
  function sync(f) {
    const on = picked(f);
    f.querySelectorAll("[data-series-card]").forEach(card => {
      const box = card.querySelector("input[name=rel]");
      const vol = card.querySelector("input[name=volume]");
      if (vol) vol.disabled = !box.checked;
    });
    const used = new Set(on.map(b => b.closest("[data-series-card]").querySelector("input[name=volume]")?.value).filter(Boolean));
    on.forEach(b => {
      const vol = b.closest("[data-series-card]").querySelector("input[name=volume]");
      if (vol && !vol.value) { let n = 1; while (used.has(String(n))) n++; vol.value = String(n); used.add(String(n)); }
    });
    const ready = on.length >= 2;
    const btn = f.querySelector("[data-series-preview]");
    if (btn) btn.disabled = !ready;
    const hint = f.querySelector("[data-series-hint]");
    if (hint) hint.textContent = ready ? `${on.length} series picked.` : "Pick at least two series.";
  }
  const clearPlan = f => { const p = f.querySelector("#series-plan"); if (p) p.replaceChildren(); };
  document.addEventListener("change", e => {
    const f = form();
    if (!f || !f.contains(e.target)) return;
    const t = e.target;
    if (t.name === "rel") {
      sync(f);
      clearPlan(f);
      f.querySelector("#series-covers")?.dispatchEvent(new CustomEvent("series-picked", { bubbles: true }));
    } else if (t.name === "volume" || t.name === "target" || t.name === "library_id") {
      clearPlan(f);
    } else if (t.matches("[data-series-radio]")) {
      f.querySelector("[data-series-upload]").value = "";
      clearPlan(f);
    } else if (t.matches("[data-series-upload]")) {
      f.querySelectorAll("[data-series-radio]").forEach(r => { r.checked = false; });
      clearPlan(f);
    }
  });
  document.addEventListener("input", e => {
    const f = form();
    if (!f || !e.target.matches("[data-series-filter]")) return;
    const q = e.target.value.trim().toLowerCase();
    let shown = 0;
    f.querySelectorAll("[data-series-card]").forEach(card => {
      const hit = !q || card.dataset.name.includes(q);
      card.hidden = !hit;
      if (hit) shown++;
    });
    const none = f.querySelector("[data-series-empty]");
    if (none) none.hidden = shown > 0;
  });
  document.body.addEventListener("htmx:afterSwap", e => {
    const f = form();
    if (f && e.detail.target?.id === "series-covers") {
      const up = f.querySelector("[data-series-upload]");
      const radios = [...f.querySelectorAll("[data-series-radio]")];
      if (radios.length && !(up && up.files && up.files.length) && !radios.some(r => r.checked)) radios[0].checked = true;
      clearPlan(f);
    }
    if (f && e.detail.target?.id === "series-cards") { sync(f); clearPlan(f); }
  });
})();

// CBZ editor: warn before leaving with edits that are neither in the library nor downloaded (a reload empties the page).
(() => {
  let applying = false;
  const writes = event => /\/tools\/cbz\/(bulk\/apply|f\/)/.test(event.detail.pathInfo?.requestPath || "") && event.detail.requestConfig?.verb === "post";
  document.body.addEventListener("htmx:beforeRequest", event => { if (writes(event)) applying = true; });
  document.body.addEventListener("htmx:afterRequest", event => { if (writes(event)) applying = false; });
  window.addEventListener("beforeunload", event => {
    if (applying || document.querySelector("#cbz-list [data-dirty]")) event.preventDefault();
  });
  const downloaded = rows => rows.forEach(row => {
    if (!row.textContent.includes("not in the library")) row.removeAttribute("data-dirty");
  });
  document.addEventListener("click", event => {
    const link = event.target.closest("#cbz-list a[download]");
    if (link) downloaded([link.closest(".t-row")]);
  });
  document.addEventListener("submit", event => {
    if (event.target.id !== "cbz-form") return;
    downloaded([...event.target.querySelectorAll("input[name=ids]:checked")].map(box => box.closest(".t-row")));
  });
})();
