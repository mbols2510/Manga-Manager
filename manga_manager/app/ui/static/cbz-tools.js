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
