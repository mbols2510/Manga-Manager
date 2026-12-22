// Presentation preferences and keyboard navigation. No account data is stored here.
(() => {
  const preference = {
    get() { try { return localStorage.getItem('mm-theme') === 'classic' ? 'classic' : 'royal'; } catch { return 'royal'; } },
    set(value) { try { localStorage.setItem('mm-theme', value); } catch {} },
  };
  const applyTheme = (value) => {
    const theme = value === 'classic' ? 'classic' : 'royal';
    document.documentElement.dataset.theme = theme;
    document.querySelectorAll('[data-theme-choice]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.themeChoice === theme)));
    document.querySelectorAll('[data-theme-check]').forEach(check => { check.hidden = check.dataset.themeCheck !== theme; });
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = theme === 'classic' ? '#08080a' : '#101016';
  };
  applyTheme(preference.get());
  document.querySelectorAll('[data-shortcut-hint]').forEach(hint => {
    hint.textContent = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ K' : 'Ctrl K';
  });
  window.addEventListener('storage', event => { if (event.key === 'mm-theme') applyTheme(preference.get()); });
  document.addEventListener('click', event => {
    const choice = event.target.closest('[data-theme-choice]');
    if (choice) { preference.set(choice.dataset.themeChoice); applyTheme(choice.dataset.themeChoice); }
  });

  const search = document.getElementById('page-search');
  const drawer = document.getElementById('mobile-nav');
  if (!search) return;
  const input = document.getElementById('page-search-input');
  const links = Array.from(search.querySelectorAll('[data-search-page]'));
  const empty = search.querySelector('.search-empty');
  const visibleLinks = () => links.filter(link => !link.hidden);
  const filter = () => {
    const query = input.value.trim().toLocaleLowerCase();
    links.forEach(link => { link.hidden = !link.textContent.toLocaleLowerCase().includes(query); });
    empty.hidden = visibleLinks().length > 0;
  };
  const openSearch = () => {
    if (drawer && drawer.open) drawer.close();
    if (!search.open) search.showModal();
    input.value = ''; filter(); input.focus();
  };
  input.addEventListener('input', filter);
  document.querySelectorAll('[data-open-search]').forEach(button => button.addEventListener('click', openSearch));
  document.querySelectorAll('[data-open-nav]').forEach(button => button.addEventListener('click', () => { if (drawer && !drawer.open) drawer.showModal(); }));
  document.addEventListener('keydown', event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') { event.preventDefault(); search.open ? search.close() : openSearch(); }
    if (!search.open) return;
    const options = visibleLinks();
    const index = options.indexOf(document.activeElement);
    if (event.key === 'ArrowDown' && options.length) { event.preventDefault(); options[(index + 1) % options.length].focus(); }
    if (event.key === 'ArrowUp' && options.length) { event.preventDefault(); options[index <= 0 ? options.length - 1 : index - 1].focus(); }
    if (event.key === 'Enter' && document.activeElement === input && options.length) { event.preventDefault(); options[0].click(); }
  });
  for (const dialog of [search, drawer]) {
    if (!dialog) continue;
    dialog.addEventListener('click', event => {
      if (event.target !== dialog) return;
      const box = dialog.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    });
  }
  document.addEventListener('click', event => {
    const appearance = document.querySelector('.appearance[open]');
    if (appearance && !appearance.contains(event.target)) appearance.open = false;
  });
})();

(() => {
  const search = document.getElementById("settings-search");
  if (!search) return;
  const result = document.getElementById("settings-results");
  const overview = document.getElementById("settings-overview");
  const migration = document.getElementById("v3-h");
  const openedForSearch = new Set();
  const normalize = value => value.toLocaleLowerCase().replace(/[._-]/g, " ");

  function filterSettings() {
    const words = normalize(search.value).trim().split(/\s+/).filter(Boolean);
    const matches = text => words.every(word => normalize(text).includes(word));
    const searching = words.length > 0;
    let count = 0;
    overview.hidden = searching;
    migration.hidden = searching && !matches(migration.textContent);
    document.querySelectorAll("[data-settings-group]").forEach(group => {
      const fields = [...group.querySelectorAll("[data-setting-name]")];
      fields.forEach(field => { field.hidden = !matches(field.dataset.settingName); });
      const visible = fields.filter(field => !field.hidden).length;
      count += visible;
      group.hidden = visible === 0;
      if (searching && visible && group.tagName === "DETAILS" && !group.open) {
        group.open = true;
        openedForSearch.add(group);
      }
    });
    if (!searching) {
      openedForSearch.forEach(group => {
        if (!group.querySelector('[aria-invalid="true"]')) group.open = false;
      });
      openedForSearch.clear();
    }
    if (searching && !migration.hidden) count++;
    result.hidden = !searching;
    result.textContent = count ? `${count} match${count === 1 ? "" : "es"}` : "No settings match your search.";
  }

  search.addEventListener("input", filterSettings);
  filterSettings();
  document.querySelector(".settings-index").addEventListener("click", event => {
    const link = event.target.closest("a[href^='#']");
    if (!link) return;
    search.value = "";
    filterSettings();
    const target = document.getElementById(link.hash.slice(1));
    if (target?.tagName === "DETAILS") target.open = true;
  });
  document.body.addEventListener("htmx:afterSettle", event => {
    if (event.target.id !== "settings-form") return;
    const invalid = event.target.querySelector('[aria-invalid="true"]');
    if (invalid) {
      search.value = "";
      invalid.closest("details")?.setAttribute("open", "");
    }
    filterSettings();
    if (invalid) invalid.focus();
  });
})();

(() => {
  let diagramOpen = false;
  document.body.addEventListener("htmx:beforeSwap", event => {
    if (event.detail.target?.id === "wf-graph") {
      diagramOpen = Boolean(event.detail.target.querySelector("[data-workflow-diagram]")?.open);
    }
  });
  document.body.addEventListener("htmx:afterSwap", event => {
    if (event.target.id !== "wf-graph") return;
    const diagram = event.target.querySelector("[data-workflow-diagram]");
    if (diagram) diagram.open = diagramOpen;
  });
})();

// Filter forms that apply on change, and the grid/list choice of the Suwayomi Library (remembered on this device).
(() => {
  document.addEventListener('change', event => { event.target.closest('form[data-autosubmit]')?.requestSubmit(); });
  const items = document.getElementById('sw-items');
  const show = view => {
    items?.classList.toggle('list', view === 'list');
    document.querySelectorAll('[data-view]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.view === view)));
  };
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-view]');
    if (!button) return;
    try { localStorage.setItem('mm-sw-view', button.dataset.view); } catch {}
    show(button.dataset.view);
  });
  try { show(localStorage.getItem('mm-sw-view') === 'list' ? 'list' : 'grid'); } catch {}
})();
