# Royal interface

The dashboard uses a shared dark design system across Updates, Libraries, Aliases, Settings and all eleven tools. The existing routes, forms, roles and chapter operations are retained.

- **Appearance** in the top bar switches between Royal purple and Classic dark. This device preference is saved locally in the browser; it does not change library or account settings.
- **Ctrl+K / Command+K** opens page search. Type a page or tool name, use the arrow keys to select a result, and press Enter. Escape closes the dialog.
- On phones, the menu button opens the navigation drawer. Tools remain reachable through their tabs and page search.
- Updates groups its filters into search, library, update type and media. Cover density and mature-cover reveal controls still work. Mature frames and 18+ badges use the existing settings and frame files.
- Settings has section shortcuts above the form. Viewer access stays read-only.

The shared styles are in `manga_manager/app/ui/static/royal.css`; `interface.js` handles presentation preferences and navigation dialogs. The logo in `brand-logo.png` is a transparent adaptation of the owner-provided emblem. The login page keeps its own inline styles so it remains usable when a proxy serves stale shell styles. PWA shell caching includes the new public assets and never caches account pages or API responses.

The redesign was checked with synthetic records and mocked external services. Connecting a real Kavita or Suwayomi still uses the repository's usual setup.

## 5.3.0

The Suwayomi page has tabs (Library, Scans, Sources, Downloads, Categories) styled like the tool tabs, with page styles
in `static/suwayomi.css` on top of the tokens in `royal.css`. Updates shows a panel for new series that wait for approval.

## 5.3.1 to 5.3.3

**Choose manga** on Tools > Covers opens in a dialog. Updates refreshes its counters and newest-series card by itself. Pages show times in the container `TZ`.
