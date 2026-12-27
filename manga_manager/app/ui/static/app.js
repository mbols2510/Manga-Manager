// htmx wiring: swap 422 (form errors), toasts, dialogs. No framework, no build step.
(() => {
  if (window.htmx) {
    htmx.config.responseHandling = [
      {code: "204", swap: false},
      {code: "[23]..", swap: true},
      {code: "422", swap: true, error: false},
      {code: "[45]..", swap: false, error: true},
    ];
    htmx.config.allowEval = false;
  }
  // Status cards poll every 60 s; skip the poll while the tab is hidden. (An hx-trigger filter would need eval,
  // which is switched off above.) The first check and "Check again" are never skipped.
  document.addEventListener("htmx:beforeRequest", e => {
    const el = e.detail.elt;
    if (document.hidden && el && el.classList.contains("sc") && !el.classList.contains("is-loading")) e.preventDefault();
  });
  const toasts = () => document.getElementById("toasts");
  function toast(msg, kind) {
    const el = document.createElement("div");
    el.className = "toast" + (kind === "error" ? " error" : "");
    el.textContent = msg;
    toasts().append(el);
    setTimeout(() => el.remove(), 3200);
  }
  // HX-Trigger {"mm-toast": "text"} or {"mm-toast": {"message": "text", "kind": "error"}}
  document.body.addEventListener("mm-toast", e => {
    const d = e.detail || {};
    toast(d.message || d.value || "", d.kind);
  });
  // A dialog's content always goes INSIDE its .modal-body. A trigger inside a list that has hx-swap="outerHTML"
  // inherits that swap style, which used to replace the .modal-body itself: the next Edit then had no target
  // ("#wizard-body" gone) and nothing loaded until the page was refreshed.
  document.body.addEventListener("htmx:beforeSwap", e => {
    const t = e.detail && e.detail.target;
    if (t && t.classList && t.classList.contains("modal-body")) e.detail.swapOverride = "innerHTML";
  });
  document.body.addEventListener("mm-saved", () => document.querySelectorAll("dialog.modal[open]").forEach(d => d.close()));
  document.body.addEventListener("htmx:afterSwap", e => {
    const d = e.target.closest && e.target.closest("dialog.modal");
    if (d && !d.open) d.showModal();
    if (e.target.dataset && e.target.dataset.modal !== undefined) {
      const dlg = document.getElementById(e.target.dataset.modal);
      if (dlg && !dlg.open) dlg.showModal();
    }
  });
  document.body.addEventListener("htmx:sendError", () => toast("Could not reach the server.", "error"));
  document.body.addEventListener("htmx:responseError", e => {
    if (!e.detail.xhr.getResponseHeader("HX-Trigger")) toast("Request failed (HTTP " + e.detail.xhr.status + ").", "error");
  });
  document.addEventListener("click", e => {
    const close = e.target.closest("[data-close]");
    if (close) close.closest("dialog").close();
    const dlg = e.target;
    if (dlg.tagName === "DIALOG" && dlg.classList.contains("modal")) dlg.close(); // backdrop click
  });
  // choosing a Kavita library suggests its first folder when the path is still empty
  document.addEventListener("change", e => {
    if (e.target.name !== "kavita_library_id" || e.target.tagName !== "SELECT") return;
    const folder = e.target.selectedOptions[0] && e.target.selectedOptions[0].dataset.folder;
    const path = e.target.form.elements.path;
    if (folder && path && !path.value.trim()) {
      path.value = folder;
      path.dispatchEvent(new Event("input", {bubbles: true}));
    }
  });
})();

// ---- Updates page: reveal blurred covers, density, refresh when a run finished ----
(() => {
  const store = {get(k) { try { return localStorage.getItem(k); } catch { return null; } },
                 set(k, v) { try { localStorage.setItem(k, v); } catch {} }};
  document.addEventListener("click", e => {
    const veil = e.target.closest(".veil");
    if (veil) { e.preventDefault(); veil.closest(".cover").classList.remove("blurred"); veil.remove(); }
  });
  const reveal = document.getElementById("reveal");
  if (reveal) {
    reveal.checked = store.get("mm-reveal") === "1";
    document.body.classList.toggle("reveal-all", reveal.checked);
    reveal.addEventListener("change", () => {
      store.set("mm-reveal", reveal.checked ? "1" : "0");
      document.body.classList.toggle("reveal-all", reveal.checked);
    });
  }
  const dense = (on, save = true) => {
    document.body.classList.toggle("dense", on);
    const a = document.getElementById("dense0"), b = document.getElementById("dense1");
    if (a && b) { a.setAttribute("aria-pressed", String(!on)); b.setAttribute("aria-pressed", String(on)); }
    if (save) store.set("mm-dense", on ? "1" : "0");
  };
  if (document.getElementById("dense0")) {
    dense(store.get("mm-dense") === "1", false);
    document.getElementById("dense0").addEventListener("click", () => dense(false));
    document.getElementById("dense1").addEventListener("click", () => dense(true));
  }
  // the run bar polls; when its signature changes (a run started or finished, a new update) reload the list,
  // but only near the top so a scrolled list is not yanked away
  let sig = null;
  const refresh = () => {
    const f = document.getElementById("uf");
    if (!f || window.scrollY >= 400) return false;
    htmx.trigger(f, "refresh");
    // the counters, summary and newest-series card are only drawn with the page: take them from a fresh copy
    htmx.ajax("GET", "/updates", {target: "#ustats", select: "#ustats", swap: "outerHTML"});
    return true;
  };
  document.body.addEventListener("htmx:afterSwap", e => {
    if (!e.target || e.target.id !== "runbar") return;
    const now = e.target.dataset.sig;
    // a change seen while scrolled down stays pending: the next poll tries again
    if (sig === null || now === sig || refresh()) sig = now;
  });
  document.addEventListener("DOMContentLoaded", () => { const r = document.getElementById("runbar"); if (r) sig = r.dataset.sig; });
  document.body.addEventListener("refresh-updates", refresh);
})();
