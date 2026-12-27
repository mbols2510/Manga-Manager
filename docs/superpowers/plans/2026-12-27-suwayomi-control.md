# 5.3.0 Implementation Plan

> **For agentic workers:** use superpowers:subagent-driven-development, task by task, in order.

**Goal:** approve new series, run Suwayomi from Manga Manager, covers in the cover picker.
**Architecture:** an `hold` action in the pipeline plus `tool_state`; a `suwayomi-scan` job that drives Suwayomi per
manga; htmx pages under `/suwayomi`.
**Tech stack:** FastAPI, Jinja2, htmx, SQLAlchemy/PostgreSQL, pytest, httpx.MockTransport.
**Spec:** `docs/superpowers/specs/2026-12-27-suwayomi-control-design.md`

## Global constraints
- Branch `Develepmont`. Tests: `docker compose -f dev/compose.test.yml --profile test run --rm tests`
  (`-e PYTEST_ARGS="-q tests/v4/x.py"` for one file). Test first.
- No new dependency. No migration: state goes in `tools/kv.KV`. Simplest code that works; follow the file's style.
- UI: tokens and classes of `royal.css` / `tools.css` (`pill`, `btn sm sig|ghost`, `tl-tabs`, `tl-row`, `status`),
  works at 360 px, keyboard focus visible, labels on every control, no inline JS or `hx-on`.
- Copy: plain English, sentence case, no em dashes, no filler.
- Every POST uses `admin_write`; hide admin controls from viewers.
- Commit per task, message ends `Co-Authored-By: Claude Sonnet 5.6 <noreply@anthropic.com>`.

## Review focus
1. A second batch of an approved series before Kavita scanned it must not wait again.
2. Suwayomi down or slow during a scan: no source gets paused because Suwayomi itself is unreachable.
3. A manga in a source that was switched off mid-scan is not queued.
4. A held folder that disappears leaves the approval list.
5. Switching scanning on twice must not overwrite the stored Suwayomi values with the already-zeroed ones.

## Task 1: approval of new series
**Files:** create `app/pipeline/approvals.py`, `app/ui/approvals.py`, `templates/_approvals.html`; modify
`pipeline/engine.py`, `pipeline/config.py`, `settings_store.py`, `ui/updates.py`, `templates/updates.html`,
`templates/_simulate.html`, `ui/__init__.py`, `ui/settings_page.py`, `tests/v4/conftest.py` or the pipeline fixtures;
test `tests/v4/pipeline/test_approvals.py`.
**Interfaces (produces):** `Approvals(sessionmaker)` with `async approved(id:int)->bool`, `async hold(entry:dict)`,
`async approve(id:int)`, `async forget(id:int)`, `async pending()->list[dict]` (entry: `id,title,source,library,
kavita_library_id,chapters,folder`; `pending` drops entries whose `folder` path is gone). Setting
`pipeline.approve_new: (True, bool)`. Decision action `"hold"`.
**Rule:** hold when the setting is on, `existing is None`, no alias name, destination has no chapter file, and not
approved. A held folder is `mark_skipped`; approve and alias both call `scanner.reset_skips()` and
`service.trigger("pipeline")`.
**UI:** panel "New series waiting for you" above the run bar on `/updates` (admins), card = `/thumb/{id}.png`, title,
source, library, chapter count, buttons "Approve" and "No, already in Kavita". The second loads a form with
`<input list>` of that Kavita library's series names, `similar_series` best guesses first; submit calls
`services.aliases.save_alias(suwayomi_title=..., kavita_name=...)` and rejects a name not in the list.
Routes: `POST /approvals/{id}/approve`, `GET /approvals/{id}/alias`, `POST /approvals/{id}/alias`. A count pill on
the Updates nav item.
**Tests:** new series is held and nothing moves; after `approve` the next run moves it; a second batch moves without
asking; alias choice files into the chosen series' folder; unknown series name is refused (422); setting off moves as
before; preview lists `hold`; viewer gets no buttons and 403 on POST; gone folder leaves `pending()`.

## Task 2: Suwayomi client and scan engine
**Files:** modify `clients/suwayomi.py`, `settings_store.py`, `factory.py`; create `app/pipeline/suwa_scan.py`;
test `tests/v4/test_suwa_scan.py`.
**Interfaces (produces):**
client: `scan_library()->list[dict]` (`id,title,source_id,source,status,categories:[{id,name,include}],unread,
started,chapter_count,chapter_ids:set,update_strategy`), `server_settings()->dict`, `set_server_settings(**v)`,
`fetch_chapters(id)->list[{id,number,name}]` (mutation `fetchMangaAndChapters`, timeout 120 s), `queue()->
{"state":str,"items":[{chapter_id,manga_id,title,chapter,state,progress,tries}]}`, `start_downloader()`,
`stop_downloader()`, `clear_downloader()`, `dequeue(ids)`, `move_to_top(chapter_id)`, `sources()->
[{id,name,lang,icon_url,pkg}]`, `source_icon(source_id)->(bytes,mime)|None` (only paths under
`/api/v1/extension/icon/`), `extensions()->[{pkg,name,lang,version,has_update,obsolete,installed}]`,
`refresh_extensions()`, `update_extensions(pkgs)`, `category_flags()`, `set_category(id, in_update, in_download)`.
Field names are the live API's: check against Suwayomi 2.4 (`UpdateExtensionsInput {ids, patch{update}}`,
`UpdateCategoryInput {id, patch{includeInUpdate, includeInDownload}}`, `IncludeOrExclude EXCLUDE|INCLUDE|UNSET`,
`ReorderChapterDownloadInput {chapterId, to}`).
engine: `ScanEngine(deps)` with `async run(source_id:str|None=None, manga_id:int|None=None)->dict`, `progress`
(`{done,total,current}|None`), `stop()`, `async state()->dict` (`disabled:{sid:"you"|"auto"}, strikes:{sid:n},
errors:{sid:str}, last:{...}`), `async set_source(sid, on:bool)` (off also dequeues that source's queued chapters and
clears strikes on), `async enable(on:bool)` (stores / restores Suwayomi values, sets `suwayomi.scan_enabled`).
Settings `suwayomi.scan_enabled (False)`, `suwayomi.scan_interval_hours (6, clamp 1..168)`. Job `suwayomi-scan`
ticks every 60 s; gate: enabled, interval passed since the newest `runs` row of that job, Suwayomi configured.
Job `suwayomi-scan-now` is not needed: `run` is called through the runner with arguments held on the engine.
**Behaviour:** sources run in parallel, at most `maxSourcesInParallel`, manga of a source one after another. Skip
rules: category EXCLUDE on any of its categories; if any category anywhere is INCLUDE the manga needs one; 
`excludeNotStarted` and it has chapters and none read; `excludeCompleted` and status COMPLETED;
`excludeUnreadChapters` and unread > 0; updateStrategy `ONLY_FETCH_ONCE` with chapters. `manga_id` ignores the rules;
a disabled source is never scanned. New = ids not in `chapter_ids` before. Queue a new chapter unless the Kavita
series folder (found like `engine.decide`: alias, then title) already holds its number and the manga's source rank is
0; categories `includeInDownload == EXCLUDE` queue nothing. A source with >=1 attempted and all failed gets a strike;
any success resets it; 3 strikes disables it with "auto" and queues an ntfy/discord message. If Suwayomi `ping` fails
the run aborts with an error and no strikes.
**Tests:** one per behaviour sentence above, with a fake client object (no HTTP), plus MockTransport tests for
`scan_library` and `fetch_chapters` shapes.

## Task 3: Suwayomi pages
**Files:** modify `ui/suwayomi_page.py`, `templates/suwayomi.html`, `ui/render.py` (description), `static/pages.css`
or a new `static/suwayomi.css`; create `templates/suwayomi/_tabs.html, scans.html, _scan_status.html, sources.html,
downloads.html, _queue.html, categories.html`; test `tests/v4/test_suwayomi_control.py`.
**Consumes:** Task 2's client and `request.app.state.suwa_scan`.
**Routes:** `/suwayomi` (Library, as now plus source logo in the pill and "Scan" per manga), `/suwayomi/scans`
(enable switch with what it changes spelled out, interval, "Scan now", stop, progress polling every 2 s only while
running, last result, errors), `/suwayomi/sources` (logo, name, manga count, on/off, paused reason, "Scan now",
update button when `has_update`, obsolete pill, "Check for updates", "Update all"), `/suwayomi/downloads` (state,
start, stop, clear, retry failed, per item move to top and remove; polls every 3 s), `/suwayomi/categories`
(two selects per category), `/suwayomi/icon/{source_id}` (login required, cached 1 day, falls back to 404).
**Tests:** every tab renders for admin and viewer; viewer POSTs are 403; Suwayomi down shows a message not a 500;
source toggle persists; icon route rejects a non-extension path.

## Task 4: covers picker with pictures
**Files:** modify `tools/covers_ui.py`, `templates/tools/_covers_list.html`, `static/tools.css`; create
`templates/tools/_cover_results.html`; test `tests/v4/tools/` covers test file.
**Interfaces:** `GET /tools/covers/{series_id}/search?manga=<text>` -> at most 15 matches (all words, title or source,
casefold), each a button with `/thumb/{id}.png`, title, source that posts `manga="Title - Source #id"` to the
existing `/tools/covers/{series_id}/link`. Empty text returns nothing. The datalist goes away. Input:
`hx-get` with `input changed delay:250ms`.
**Tests:** search returns matching manga with its thumb url; empty query returns no buttons; admin only.

## Task 5: release
Version `5.3.0`, `CHANGELOG.md`, README section, `docs/INTERFACE.md`; screenshots check; PR `Develepmont` -> `main`,
merge, `gh release create v5.3.0`, dismiss the three Pillow alerts, bump the override tag, deploy.
