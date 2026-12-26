# Covers page - plan

> REQUIRED SUB-SKILL: superpowers:executing-plans.

**Spec:** ../specs/2026-12-27-covers-page-design.md
**Constraints:** links affect covers only; default monthly on only for series in `cover_uploads`; every 30 days,
first run 30 days after install; no migration (`tool_state` namespace `covers`).
**Review focus:** unhooked series touched by no job; chosen manga gone from library (listed as failed, no fallback);
missing thumbnail; Kavita upload error; viewer role cannot change links.

### Task 1: links and matching - tools/covers.py
Produces: `automatic(series: KSeries, book: AliasBook, mangas: list[SuwaManga], official_category: str) -> SuwaManga|None`;
`pick(series, link: dict|None, book, mangas, official_category) -> SuwaManga|None` (link = {"manga_id": int|None,
"unhooked": bool, "monthly": bool|None}); `load_links(sm) -> dict[int, dict]`.
Test: tests/v4/tools/test_covers_page.py.
- [ ] tests (normal over official incl. alias to official; unhooked None; chosen wins; chosen gone None), implement, commit

### Task 2: first-time step honours links - pipeline/followup.fix_covers
- [ ] test (unhooked not uploaded nor written; chosen used), implement, commit

### Task 3: service and monthly job
`Covers(sessionmaker, suwayomi, kavita, settings, data_dir)`: `rows()`, `save(series_id, **changes)`,
`run(only: int|None=None, force: bool=False) -> {"checked","set","failed","error"}`, `due() -> bool`.
`PipelineStore.cover_series_ids() -> set[int]`. Setting `covers.monthly` (True). Jobs "covers" (scheduled),
"covers-now" (button) in tools/setup.py.
- [ ] tests (default on/off, unchanged skipped, force, failure listed, due: not on first call, after 30 days), implement, commit

### Task 4: page Tools > Covers
tools/covers_ui.py (`/tools/covers`, POST link/unhook/auto/monthly/set/run with admin_write), templates
tools/covers.html and tools/_covers_list.html, tab in ui_common.TABS. Docs: docs/covers.md, CHANGELOG.
- [ ] page tests (renders, actions, viewer refused), implement, commit
- [ ] look at it in a browser
