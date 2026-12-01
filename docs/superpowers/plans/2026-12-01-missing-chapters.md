# Missing Chapters Tab Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A "Missing" tab listing Kavita manga series with gaps in whole chapter numbers, plus a dashboard link; release 3.4.0.

**Architecture:** New tool `tools/missing_chapters.py` (Flask blueprint, like `collections.py`). A background job fetches series + chapters from Kavita, computes gaps with a pure function, caches the result in `db.kv` namespace `miss`. Page and API only read the cache. Ignored series ids live in the same namespace.

**Tech Stack:** Flask, psycopg kv store, `kavita.KavitaClient`, vanilla JS, pytest (needs `TEST_DATABASE_URL`).

**Spec:** `docs/superpowers/specs/2026-12-01-missing-chapters-design.md`

## Global Constraints

- Gap = whole numbers between lowest and highest existing whole chapter number that are absent. Decimals (20.1, 20.5) ignored: neither present nor missing.
- A chapter with `minNumber`/`maxNumber` range covers every whole number min..max. Chapters with number `-100000` or `isSpecial` are skipped; series with no usable chapters are skipped.
- Libraries: Kavita library `type == 0` (Manga) unless setting `miss.library_ids` (comma ids, `parse_ids` from collections) is non-empty.
- Settings: `miss.enabled` (bool, default True), `miss.interval_hours` (int, default 6), `miss.library_ids` (text, default ""), env names `MISS_ENABLED`, `MISS_INTERVAL_HOURS`, `MISS_LIBRARY_IDS`.
- Version bump to `3.4.0`; release notes `docs/releases/3.4.0.md` in the style of 3.3.5.md.

## Review Focus

- Series whose chapters start at 0 or >1 (e.g. 125..148): gaps only inside min..max, never before the first.
- Chapter file spanning a range (min != max): all numbers inside count as present.
- Kavita unreachable / not configured: job records an error, page shows it, old cached result kept.
- Ignoring a series that is not in the result (or twice) is harmless; un-ignore restores it.
- Series where a chapter lookup fails: skipped with a warning, rest of the run completes.

---

### Task 1: Gap logic and Kavita library listing

**Files:**
- Modify: `manga_manager/kavita.py` (add `KavitaClient.libraries()` next to `all_series`)
- Create: `manga_manager/tools/missing_chapters.py` (pure functions only in this task)
- Test: `tests/test_missing_chapters.py`

**Interfaces:**
- Produces: `KavitaClient.libraries() -> list[dict]` (GET `/api/Library/libraries`, `_check`ed).
- Produces: `find_missing(chapters: list[dict]) -> list[int]` — takes `KavitaClient.series_chapters()` output (keys `minNumber`, `maxNumber`, `isSpecial`).
- Produces: `to_ranges(nums: list[int]) -> list[list[int]]` — `[3,7,8,9] -> [[3,3],[7,9]]`.

- [ ] **Step 1: Write failing tests** in `tests/test_missing_chapters.py` (no DB): `find_missing([ch(1),ch(2),ch(5)]) == [3,4]`; start not at 1: `find_missing([ch(125),ch(127)]) == [126]`; decimals ignored: `[ch(1),ch(1.5),ch(2)] == []` and `[ch(1),ch(2.5),ch(4)] == [2,3]`; range: `[ch(1),ch(2,4),ch(5)] == []`; specials/-100000 only: `== []`; `to_ranges([3,7,8,9]) == [[3,3],[7,9]]`, `to_ranges([]) == []`. Helper `ch(lo, hi=None)` builds `{"minNumber": lo, "maxNumber": hi or lo, "isSpecial": False}`.
- [ ] **Step 2: Run** `python -m pytest tests/test_missing_chapters.py -q` → FAIL (import error).
- [ ] **Step 3: Implement** the three functions above. A decimal chapter does not count as present for whole numbers (only `int` values in min..max range for whole-number min/max; skip chapters whose min is not an integer).
- [ ] **Step 4: Run** same command → PASS.
- [ ] **Step 5: Commit** `git add -A && git commit -m "Add missing-chapter gap logic"`.

### Task 2: Checker, blueprint, settings

**Files:**
- Modify: `manga_manager/tools/missing_chapters.py`, `manga_manager/tools/__init__.py` (add `"missing_chapters"` to `TOOL_MODULES`)
- Create: `manga_manager/templates/missing_chapters.html`, `manga_manager/static/missing_chapters.js`
- Modify: `manga_manager/templates/_tools_nav.html` (key `missing`, label `Missing`, endpoint `missing_chapters.page`, a simple SVG icon, placed after `cbz`)
- Test: `tests/test_missing_chapters.py`

**Interfaces:**
- Consumes: Task 1 functions; `ctx.db.kv_get/kv_set("miss", key)`; `ctx.cfg.kavita_url/kavita_api_key`; `ctx.jobs.add("missing", fn, interval, run_on_start=False)`.
- Produces: `class Checker(ctx)` with `run() -> dict` (writes kv `result` = `{"checked": iso, "error": str|None, "series": [{"id","name","library_id","missing": [[lo,hi],...],"count": int}]}`; on failure keeps previous `series` and sets `error`; guarded by a `threading.Lock`, returns `{"error": "already running"}` if busy), `ignored() -> set[int]` (kv `ignored`, list of ids), `state` dict `{"running": bool}`.
- Produces: `init(ctx) -> Blueprint("missing_chapters")` with routes: `GET /missing` (page, `active="missing"`, `page_title="Missing chapters"`), `GET /api/missing/status` → `{running, checked, error, interval_hours, series: [...result series each with "ignored": bool], ignored_count}`, `POST /api/missing/check` → `{"started": ctx.jobs.trigger("missing")}`, `POST /api/missing/ignore/<int:sid>` and `DELETE /api/missing/ignore/<int:sid>` → `{"ignored": [ids]}`.

- [ ] **Step 1: Failing tests** (use `ctx` fixture and a `FakeKavita` with `libraries()`, `all_series()` returning `KavitaSeries`, `series_chapters(id)`; patch via `Checker.client` factory attribute): run lists only type-0 libraries' series with gaps and sorts by count desc; `miss.library_ids` override works (set via `ctx.settings`); a failing `series_chapters` for one series skips only that one; kavita error keeps old result and sets `error`; Flask test client (pattern: `test_collections.py::test_rule_api`): `POST ignore` twice then `GET status` shows `ignored: true` and `ignored_count == 1`, `DELETE` clears it; `GET /missing` returns 200.
- [ ] **Step 2: Run** `python -m pytest tests/test_missing_chapters.py -q` → new tests FAIL.
- [ ] **Step 3: Implement** `Checker`, `init`, `register(Setting(...))` for the three settings (group "Missing chapters"). Authenticate by calling `KavitaClient(cfg.kavita_url, cfg.kavita_api_key, "MangaManagerMissing")`; chapters fetched with a `ThreadPoolExecutor(6)` as in `collections.py`. Log activity via `ctx.db.log_activity("missing", "run", f"{n} series with missing chapters")` only when a run finishes.
- [ ] **Step 4: Page** `missing_chapters.html` extends `tool_base.html` (pattern: `collections.html`): status card (last check, error), buttons Check now / toggle Ignored view, list of series (name, count, ranges as `3, 7–9`, Ignore/Restore button). `missing_chapters.js` polls `/api/missing/status` every 5s while running, renders with an `esc()` helper as in `collections.js`; Ignore/Restore call the API then re-render.
- [ ] **Step 5: Run** tests → PASS; run full suite `python -m pytest -q`.
- [ ] **Step 6: Commit** `git add -A && git commit -m "Add Missing chapters tab (#16)"`.

### Task 3: Dashboard link

**Files:**
- Modify: `manga_manager/web.py` (index route: `missing=len([...])` computed from `ctx.db.kv_get("miss","result")` minus `kv_get("miss","ignored")` when `ctx` is set, else 0), `manga_manager/templates/index.html` (after `<p class="summary">`: if `missing` a link `<a class="pill bad" href="{{ url_for('missing_chapters.page') }}">N series missing chapters</a>`, guarded by `has_endpoint`)
- Test: `tests/test_missing_chapters.py`

- [ ] **Step 1: Failing test:** with kv result of 2 series (1 ignored), `GET /` contains "1 series missing chapters" (follow how existing tests build the full app, e.g. `tests/test_pwa.py`); with none, the text is absent.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** full suite → PASS.
- [ ] **Step 5: Commit** `git commit -am "Link missing chapters from the dashboard"`.

### Task 4: Live check, release 3.4.0

- [ ] **Step 1:** Run the Checker against live Kavita (proxy injects credentials: `curl` works on `https://kavita.tech-bol.be`; call the Kavita endpoints read-only from a script in the scratchpad reusing `find_missing`). Expect ~15 series, e.g. "Drawn in by His Devotion" with 6 missing. Report any discrepancy.
- [ ] **Step 2:** Bump `__version__` to `3.4.0`; write `docs/releases/3.4.0.md` (Added: Missing tab, dashboard link, ignore, settings; Not tested: UI not clicked through in a real browser unless done); add README line above the 3.3.5 line.
- [ ] **Step 3:** Full suite passes. Commit, push branch `claude/vibrant-maxwell-y43ypb`.
- [ ] **Step 4:** Create GitHub release `v3.4.0` via `gh api repos/mbols2510/manga-manager/releases` (`target_commitish` = the pushed branch commit; body = release notes). Previous releases/tags to match naming: check `gh api repos/mbols2510/manga-manager/releases?per_page=3` first.
