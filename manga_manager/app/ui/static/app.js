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
