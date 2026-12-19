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
