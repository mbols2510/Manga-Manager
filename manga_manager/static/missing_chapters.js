(() => {
  const $ = (s) => document.querySelector(s);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const ranges = (r) => r.map(([a, b]) => (a === b ? a : `${a}–${b}`)).join(", ");
  let data = { series: [] }, view = "open", timer = null, pollUntil = 0;

  async function call(path, method = "GET") {
    const r = await fetch("/api/missing" + path, { method });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.statusText);
    return r.json();
  }

  function render() {
    const open = data.series.filter((s) => !s.ignored), ign = data.series.filter((s) => s.ignored);
    $("#n-ign").textContent = ign.length ? `(${ign.length})` : "";
    $("#st").textContent = data.running ? "Checking Kavita…"
      : data.error ? `Last check failed: ${data.error}`
      : data.checked ? `${open.length} series missing chapters · checked ${new Date(data.checked).toLocaleString()}` : "Not checked yet";
    const rows = view === "open" ? open : ign;
    $("#list").innerHTML = rows.length ? rows.map((s) => `
      <li class="rule"><div><b>${esc(s.name)}</b> <span class="pill bad">${s.count} missing</span>
        <div class="hint">${esc(ranges(s.missing))}</div></div>
        <button class="btn sm" type="button" data-id="${s.id}" data-act="${s.ignored ? "restore" : "ignore"}">${s.ignored ? "Restore" : "Ignore"}</button></li>`).join("")
      : `<li class="empty">${view === "open" ? "No missing chapters." : "Nothing ignored."}</li>`;
  }

  async function load() {
    data = await call("/status");
    render();
    clearTimeout(timer);
    // keep polling while a check runs, and for a few seconds after a click (the job may not have started yet)
    if (data.running || Date.now() < pollUntil) timer = setTimeout(load, 2000);
  }

  document.querySelectorAll("[data-view]").forEach((b) => (b.onclick = () => {
    view = b.dataset.view;
    document.querySelectorAll("[data-view]").forEach((x) => x.setAttribute("aria-pressed", x === b));
    render();
  }));
  $("#list").onclick = async (e) => {
    const b = e.target.closest("button[data-id]");
    if (!b) return;
    await call(`/ignore/${b.dataset.id}`, b.dataset.act === "ignore" ? "POST" : "DELETE");
    load();
  };
  $("#check").onclick = async () => {
    try {
      const { started } = await call("/check", "POST");
      if (!started) $("#st").textContent = "A check is already running…";
      pollUntil = Date.now() + 15000;
      await load();
    } catch (e) { $("#st").textContent = `Could not start the check: ${e.message}`; }
  };
  load().catch((e) => ($("#st").textContent = e.message));
})();
