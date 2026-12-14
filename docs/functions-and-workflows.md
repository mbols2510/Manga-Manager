# Manga Manager 4.0.0 — functions and workflows (reference for optimisation / new features)

Generated from a read of the 4.0.0 source in `manga_manager/app/`, `compose.yaml` and the migrations. "Line counts" are
approximate. The 3.x code that still ships (`manga_manager/*.py`, `manga_manager/tools/`) is only reachable through
`serve-legacy`, `run-once`, `check`, `hash-password` and `import-legacy` and is not described here, except where the importer uses it.

---

## 1. What it is

A single Python container (FastAPI + uvicorn, async SQLAlchemy on PostgreSQL, httpx clients, Jinja2 + htmx pages) that glues
**Suwayomi** (downloader) to **Kavita** (reader) and replaces four standalone apps (Move Manga, Double Chapters, Collection
Management, CBZ ComicInfo editor).

```
Suwayomi downloads (.cbz) ──► Manga Manager ──► Kavita libraries (folders from the `libraries` table)
        │                         │  ├─ outbox ──► ntfy / Discord (retry, digest, quiet hours)
        │                         │  ├─ PostgreSQL, schema mm4 (aliases, history, settings, outbox, trash, tool state)
        │                         │  └─ dashboard + PWA (8080), JSON API (Basic auth)
        └─ GraphQL + thumbnails ──┘
```

### Module map (`manga_manager/app/`)

| Area | Files | Role |
|---|---|---|
| Entry / wiring | `__main__.py` (uvicorn), `factory.py` (`create_app`, lifespan, middleware), `config.py` (`BootstrapSettings`), `database.py` (engine, Alembic), `models.py`, `migrations/` | process start, environment, schema |
| Settings | `settings_store.py` (typed `DEFAULTS`, env fallbacks, secrets), `categories.py`, `validation.py` | DB-backed settings, glob matching |
| Jobs | `runner.py` (`JobRunner`), `pipeline/jobs.py`, `tools/setup.py`, `tools/cbz_setup.py` | named async jobs, gates, intervals |
| Pipeline | `pipeline/engine.py` (run, decide, apply, preview), `scanner.py`, `matching.py`, `aliases.py`, `preferred.py`, `moves.py`, `mounts.py`, `scans.py`, `progress.py`, `followup.py`, `covers.py`, `comicinfo.py`, `store.py`, `services.py` (undo, re-run, reprocess), `similar.py`, `config.py` | the move-scan-notify-cover run |
| Intake | `pipeline/intake.py`, `pipeline/ao3.py`, `pipeline/assets/` | novels and fanfiction, AO3 HTML to EPUB |
| Notifications | `pipeline/notify.py` (outbox), `notify_text.py`, `digest.py`, `cover_links.py` | queue, delivery, signed cover links |
| Guard | `pipeline/guard.py`, `ui/health.py` | per-job connection requirements, status cards |
| Clients | `clients/kavita.py`, `clients/suwayomi.py`, `cache.py` | async API wrappers with a shared TTL cache |
| Web | `ui/` (pages, updates, libraries, aliases, settings_page, backup_page, health, session, render, frames, templates, static), `api/` (JSON API), `security.py`, `loop_watch.py` | dashboard, login, API |
| Tools | `tools/doubles*.py`, `missing*.py`, `cbz*.py`, `archive.py`, `collections*.py`, `combine*.py`, `workflow*.py`, `kv.py`, `settings.py`, `ui_common.py` | the Tools tabs |
| Services | `services/aliases.py`, `libraries.py`, `backup.py`, `migrate_v3.py` | shared by UI and API, backup, 3.x import |

---

## 2. Startup, CLI and process model

**CLI** (`python -m manga_manager <cmd>`): `serve-v4` (default; alias `serve`) starts uvicorn on `0.0.0.0:$PORT` (8080) with
proxy headers trusted from `FORWARDED_ALLOW_IPS` (default `*`). `import-v3 [--dry-run] [--source-schema] [-c config] [--skip-path-check]`
imports a 3.x database. `serve-legacy`, `run-once`, `check`, `hash-password` and `import-legacy` run the 3.x code (rollback).
`--version` prints `manga_manager.__version__`.

**Container** (`docker/entrypoint.sh`): refuses `PUID`/`PGID` 0, creates `/data` and `/config`, copies `config.example.yml` next to
a missing `config.yml`, chowns `/data`, drops privileges with `setpriv`, runs `python -m manga_manager serve-v4`. Health check:
`GET /health`.

**`create_app` / lifespan sequence**
1. `BootstrapSettings` (environment) -> engine on schema `MM_DB_SCHEMA` -> one shared `TTLCache` for the Kavita and Suwayomi clients.
2. Register jobs (`refresh-series-cache`, `alias-sync`, the pipeline jobs, the tool jobs, `collections`) and routers (API, UI, tools).
3. Lifespan start: Alembic `upgrade head` (unless `MM_AUTO_MIGRATE=false`), create the bootstrap admin when `users` is empty,
   apply a saved cache lifetime, install the cover frames, start the job loops and the event-loop watchdog.
4. Middleware: `Server-Timing` header, request timing log (`manga_manager.requests`, WARNING above `MM_SLOW_REQUEST_MS`),
   security headers, `Cache-Control` for static files and HTML pages.
5. Shutdown: cancel job loops, close the clients, dispose the engine.

**Concurrency**: everything is `asyncio`; file work runs in threads (`asyncio.to_thread`); each job has a single-flight lock
(`JobRunner.lock_for`), so a scheduled tick is skipped while the same job runs. The pipeline run and the Doubles bulk apply/Combine
exclude each other through those locks.

---

## 3. Configuration layers (precedence, high → low)

1. **Saved settings** (table `settings`, Settings page, Workflow tab node fields, `PUT /api/settings`). Unknown keys are rejected.
   The Workflow tab edits a subset of the same keys (`run.*`, settle, queue check, align, preferred sources, scan delay and bulk,
   covers, `dc.auto_resolve`); there are no separate overrides any more.
2. **Environment fallbacks** for the notification and public-URL settings (`ENV_FALLBACKS`: `NTFY_*`, `DISCORD_*`, `NOVELS_*`,
   `WEB_PUBLIC_URL`, `KAVITA_PUBLIC_URL`), used while the saved value is missing or empty; `SERIES_CACHE_TTL` seeds the cache lifetime.
3. **Built-in defaults** in `DEFAULTS`.

Connections (`KAVITA_URL`, `KAVITA_API_KEY`, `SUWAYOMI_*`, `DATABASE_URL`), the schema, the data dir and the bootstrap admin are
environment only (`BootstrapSettings`). The **libraries table** is data, not configuration. `config.yml` is read only by `import-v3`
and the Libraries page's "Import from config.yml".

Settings groups (key = default): run (`run.enabled` true, `run.interval_minutes` 15); pipeline (`settle_seconds` 120,
`wait_for_whole_manga` true, `check_download_queue` true, `extensions` `.cbz`, `official_library` `ADULT_OFFICIAL`,
`no_official_categories` `ADULT, ADULT_COMPLETE`, `skip_recheck_seconds` 3600, `housekeeping_minutes` 360, `keep_days` 14,
`move_workers` 4); kavita (`public_url`, `align_series_name` true, `new_series_timeout` 300, `scan_delay` 10, `scan_bulk_enabled`
false, `scan_bulk_threshold` 5, `scan_poll_interval` 15, `scan_wait_timeout` 1800); src (`enabled`, `auto_detect`,
`min_page_pct` 60); covers (`enabled`, `lock`, `write_file`, `file_name`); notify (ntfy url/topic/token/enabled, Discord webhook/enabled/emoji,
`novels_*`, `dashboard_url`, `digest`, `quiet_hours`, `delay_seconds` 10); paths (`suwayomi_downloads`, `suwayomi_thumbnails`); `cache.series_ttl_seconds` 60;
ui (`blur_categories`, `mature_categories`); tools: `dc.*`, `miss.*`, `cbz.max_upload_mb`, `col.*`. Secrets (`notify.ntfy_token`,
`notify.discord_webhook`, `notify.novels_ntfy_token`, `notify.novels_discord_webhook`) are write-only on the page and excluded from backups.

---

## 4. Core workflow: one pipeline run (`Pipeline.run`)

Triggered by the `pipeline` job (a gate ticks every 60 s and lets a run through when `run.enabled` and `run.interval_minutes`
have elapsed and the guard is green), by **Run now** (`POST /updates/run`, which also forgets remembered skips), by
`POST /api/jobs/pipeline/run`, or by **Re-run** of an update. Scheduled runs are skipped while the guard reports Suwayomi, Kavita or
the folders offline; manual runs bypass the gate.

### 4.1 Run phases

| # | Phase | Details |
|---|---|---|
| 0 | Gate / lock | job gate (enabled, interval, guard) -> per-job lock -> `runs` row |
| 1 | Folder scan | `DownloadScanner`: one `scandir` of the download root and of each manga folder, cached by directory mtime; remembered skips are not looked at again until a change or `skip_recheck_seconds`. **Nothing ready -> return "idle" with no API call** |
| 2 | Load indexes | Suwayomi library (+ categories), Kavita series (shared cache), download queue (`downloadStatus`; failure falls back to the folder timer), alias book |
| 3 | Alias sync | `sync_aliases`: official-category manga become pending aliases, no-official-yet manga become watch aliases |
| 4 | Prune | updates older than `pipeline.keep_days` deleted |
| 5 | Per-folder decide + apply | `decide` (pure, also used by Simulate) then `apply` (4.2) |
| 6 | Scans | `ScanCoordinator` collects and flushes Kavita scans (4.4) |
| 7 | Hand-off | `covers_due`, trigger `pipeline-followup` and `outbox` |
| 8 | Timings | `Run timings:` log line and `timings` in the run result |
| 9 | After-run hook | Workflow `after_run` steps |

Per-manga errors never stop the run; they are collected into the result. `--dry-run`-style behaviour is **Simulate next run**
(`Pipeline.preview`, `GET /api/pipeline/preview`): same `decide`, no writes.

### 4.2 Per-folder decision tree (`decide`, then `apply`)

1. **Ready files**: `.cbz` (setting `pipeline.extensions`) whose whole manga folder has been quiet for `settle_seconds`
   (`wait_for_whole_manga`); none -> skip "no finished chapter yet".
2. **Identify manga**: ComicInfo `<Series>` of the first file, exact folder name, then loose-normalised; ties go to the same source
   folder. No match -> skip "not found in the Suwayomi library".
3. **Pending alias** (official category, Kavita source empty) -> skip, files stay.
4. **In Suwayomi's download queue** -> wait.
5. **Library**: the manga's categories against enabled `manga` libraries (exact beats glob, longest glob wins). None -> skip
   "categories don't match any library".
6. **Workflow `skip_category` step** -> skip.
7. **Find the Kavita series** in that library: alias, Suwayomi title, ComicInfo series, folder name; name / original / localized
   name, then with bracket decorations removed, only when unambiguous.
8. **Destination**: the folder Kavita already uses (a series is never split), else the download folder name.
9. **Classify chapters**: *new*, *replaced* (same file name exists, overwritten, a backup copy goes to the trash), *duplicate*
   (same chapter number under another file name; both kept).
10. **Preferred-source plan** (section 5) may replace, drop or flag chapters; everything dropped -> files cleaned up, skip.
11. **Apply**: atomic moves with `pipeline.move_workers` threads (4.3), record each move for undo, rank bookkeeping in
    `chapter_sources`, persist read-progress **carries** for overwritten chapters, write the `updates` row and queue the
    notification, remove the emptied download folder, optional `cover.png` file.
12. **Align `<Series>`** to Kavita's name when the source renamed the manga (done during the move; see 4.3).
13. **Hooks**: Workflow `after_move` steps and `dc.auto_resolve`.

### 4.3 Moves (`pipeline/moves.py`, `mounts.py`)

`atomic_move`: rename to a hidden temp name inside the library folder (no archive extension, Kavita ignores it), then
`os.replace`; across mounts (`EXDEV`) the file is copied. When the series name must change this is **one streaming pass**: pages
copied as raw compressed bytes, `ComicInfo.xml` replaced, cheap verification (central directory, sizes, rewritten entry CRC), then
the swap; the source is removed last. `MoveStats` aggregates renamed/copied counts, MB/s and align time for the timing line.
`mounts.warn_layout` compares mounts through `/proc/self/mountinfo` (two bind mounts of one share share a device number but
cannot be renamed across) and logs a warning once per pair; the Libraries page shows the same hint.

### 4.4 Kavita scan coordination (`scans.py`)

Requests are **collected**, deduplicated and flushed one at a time `kavita.scan_delay` apart, each only once Kavita is idle
(`/api/Server/is-task-running` for ScanSeries/ScanLibrary/ScanLibraries/ScanFolder plus `/api/Server/activity` when present;
poll every `scan_poll_interval`, scan anyway after `scan_wait_timeout`). New series -> library scan; existing -> series scan; a library
scan supersedes that library's series scans; **bulk mode** (`scan_bulk_enabled`, default off): more than `scan_bulk_threshold`
updated series in one library -> one library scan; libraries are handled smallest first.

### 4.5 Read-progress preservation (`progress.py`, `followup.py`)

Before a replace, `snapshot` stores per chapter `{new_name, pages_read, old_pages, overwrite}` in the `carries` table. After the scan
the follow-up job calls `restore`: fully read stays read, partly read is mapped proportionally (`target_page`), unread untouched;
a carry gives up after a number of attempts and survives restarts.

### 4.6 Follow-up job (`pipeline-followup`, every 120 s)

A pure DB check when nothing is pending. Otherwise: wait for Kavita's scans, **link new series** to their update rows (poll Kavita up
to `new_series_timeout`), restore carries, and on housekeeping (every `housekeeping_minutes`) or after a move: sync aliases and
**fix covers** — every unlocked Kavita series of a mapped manga library that matches a Suwayomi manga gets Suwayomi's original
thumbnail (type sniffed, API fallback only if missing) via `upload-by-file` + `Upload/series` (base64 fallback for old Kavita), then
is locked (`covers.lock`); with lock off, uploads are tracked in `cover_uploads` and repeated only when the image changes. Optional
`cover.png` into the series folder.

### 4.7 Undo, re-run, reprocess (`services.py`)

Each update stores `moves` entries (`move` and `trash` with sizes and trash ids). **Undo** puts new files back in the download folder
and restores overwritten/replaced files from the trash; a file that changed since the move is skipped unless forced; idempotent;
the update is marked `undone`. **Re-run** = undo + trigger a run. **Reprocess alias** (`POST /aliases/reprocess`,
`/api/pipeline/reprocess`) moves chapters filed under the Suwayomi name into the Kavita series folder (preview with `apply=false`).

### 4.8 Notifications (`notify.py`, `notify_text.py`, `digest.py`)

`enqueue_update` writes one `outbox` row per configured channel; `deliver_due` (job `outbox`, every 60 s, API-free when nothing
is due) sends rows whose time has come. Quiet hours (`notify.quiet_hours`, container time zone) keep them queued; digest mode merges
due update rows of one channel/topic into one message; a failure retries after `60 * 2^(attempt-1)` s (cap 3600) and gives up after 8
attempts (`failed`, requeued by **Retry failed**). ntfy: JSON publish with title, text, click-through to the dashboard, cover as
icon/attachment, `notify.delay_seconds` pacing; Discord: embed per update (gold new series, red adult, green regular; rows per
status; emoji), 429 handling. Cover URLs are signed (`cover_links.sign`: HMAC-SHA256 over `cover:<kind>:<id>`, secret stored in `settings`);
`/thumb` and `/kcover` accept a session or a valid `?s=` and otherwise answer 404. `enqueue_raw` carries tool digests and Workflow notifications.

---

## 5. Preferred sources (official / uncensored) — `preferred.py`

- **Rank**: 0 normal, 1 official, 2 uncensored, 3 both; detected from `(Official)` / `(Uncensored)` in the Suwayomi title
  (`src.auto_detect`) or set on an alias ("source type").
- **`make_plan`**: for each incoming chapter and each existing file with the same `chapter_key`: higher rank -> **replace** (old file to
  the trash); lower rank -> **drop** incoming (to the trash); equal -> keep both (duplicate). A replacement with fewer than
  `src.min_page_pct` percent of the old page count is **flagged** and both are kept.
- Ranks of existing files are stored per series folder in `chapter_sources`.
- The **trash** is one table (`trash`) and one folder tree (`/data/trash/<timestamp>/`) shared by the pipeline, Doubles, Combine and
  intake; restorable until retention (`dc.trash_retention_days`) purges it.
- **Preview**: `POST /aliases/preferred-preview`, `GET /api/pipeline/preferred-preview`.

---

## 6. Aliases and auto-aliases

| Feature | Behaviour |
|---|---|
| Alias | Suwayomi title -> Kavita series name + source type, table `aliases`, case-insensitive unique |
| Official library | `pipeline.official_library` category: alias with **empty** Kavita source ("pending"): nothing moved until set |
| No official yet | `pipeline.no_official_categories`: `watch` aliases, a to-do list, still processed; dropped when the manga leaves the category or gets a version |
| Hide / unhide | `alias_hidden`, restore from the *Hidden* filter |
| Sync | job `alias-sync` every 10 min (and after saving the category settings, and in each run/housekeeping), reports categories that match no Suwayomi category |
| Suggestions | `/aliases/suggestions`, `/aliases/similar`: similar Kavita series, ranked (`similar.py`, decorations ignored, thread + cached index) |
| Move chapters | reprocess (4.7) |

The Aliases page has cover cards, badges and the filters *All, No official yet, Missing alias, Missing Kavita source, Done, Hidden*.

---

## 7. Novels and fanfiction (`pipeline/intake.py`, `ao3.py`)

Libraries of type `novel` / `fanfic` with an `intake_path`. Job `intake` (60 s; needs only Kavita; silent and API-free when nothing is
ready): `scan_inbox` (scandir) finds settled folders/files (`pipeline.settle_seconds`, no temp files), plans the filing,
converts AO3 HTML (`ao3.convert_html`: metadata, EPUB 3, generated cover, embedded images only, never fetches remote ones), writes
`<name>.part` in the destination and renames it, reuses an existing Kavita folder, backs up an overwritten file to the trash, deletes the HTML
original once the EPUB is in place, moves unusable files to `<intake>/.failed/`, scans Kavita, records an `updates` row (media `novel`)
and queues the notification (library topic, novels destination). `preview` feeds Simulate.

---

## 8. Web dashboard and API

### Pages (`ui/`, `tools/`)

`/` redirects to `/libraries` (logged in) or `/login`. Nav: `/updates`, `/libraries`, `/aliases`, `/tools`, `/settings`. Updates:
`/updates`, `/updates/list`, `/updates/status`, `/updates/run`, `/updates/{id}/undo|rerun`, `/updates/simulate`. Tools: `/tools/doubles`,
`/tools/missing`, `/tools/cbz`, `/tools/collections`, `/tools/combine`, `/tools/workflow`. Settings: `/settings`,
`/settings/status/{target}`, `/settings/test/{target}`, `/settings/outbox/retry`, `/settings/export`, `/settings/import`,
`/settings/import-v3`. Images: `/thumb/<id>.png`, `/kcover/<id>.png` (session or signed), `/frame/<category>/<n>`, `/tools/cover/<id>`. PWA:
`/manifest.webmanifest`, `/service-worker.js`, `/offline`, `/static/...`.

### JSON API (HTTP Basic with a dashboard account; GET any role, changes admin)

| Group | Endpoints |
|---|---|
| Health | `GET /health` (no login) |
| Libraries | `GET/POST /api/libraries`, `GET/PATCH/DELETE /api/libraries/{id}` |
| Discovery | `GET /api/discovery/kavita-libraries`, `/suwayomi-categories` |
| Settings | `GET /api/settings`, `PUT /api/settings` (returns all values including secrets) |
| Jobs | `GET /api/jobs`, `POST /api/jobs/{name}/run`, `GET /api/jobs/runs` |
| Pipeline | `GET /api/pipeline/preview`, `/status`, `/preferred-preview`; `POST /api/pipeline/reprocess`, `/updates/{id}/undo`, `/updates/{id}/rerun` |
| Aliases | `GET/POST /api/aliases`, `/delete`, `/hide`, `/unhide`, `GET /suggestions` |
| Backup | `GET /api/backup/export`, `POST /api/backup/import?dry_run=` |

### Security model

Scrypt password hashes (werkzeug-compatible, so 3.x hashes work); signed session cookie (30 days, `Secure` behind https, `SameSite=Lax`) with a per-session
CSRF token required on every UI change (`X-CSRF-Token` header or `csrf` field); login throttle (8 failures per 10 minutes by address and
user); `viewer` / `admin` roles enforced per route (`require_login`, `admin_write`, `require_admin`); signed cover links; plain 404 for
unsigned cover requests; `X-Frame-Options: DENY`, `nosniff`. There is no sign-up and no user management page.

### Presentation

Decorative frames for mature libraries (`ui/frames.py`, the 3.x `FrameStore`: `frames/<group>/*.png`, built-in fallback), blur categories,
18+ badge, installable PWA, htmx fragments with toasts via `HX-Trigger`.

---

## 9. Tabs

### 9.1 Doubles (`tools/doubles.py`, `doubles_bulk.py`, `doubles_ui.py`)

**Detect**: job `dc-scan` (gate ticks 60 s, runs every `dc.scan_interval_minutes`, Kavita must be up) walks the Kavita volumes/chapters of the
libraries in `dc.library_ids` (empty = every enabled manga library), keeps chapters with more than one file (optionally only when sizes differ),
stores the result in `tool_state` (`dc`). Kavita paths are mapped to container paths through the libraries table (`PathMapper`).
**Fix one chapter** (admin): keep one file, trash the others (safe-path check: inside the library folder), persist each move, rescan, drop the chapter.
**Process all** (`BulkProcessor`): preview with the default choice (official, else newest) or per-file overrides; refusals with exact reasons
(`empty_keep`, `outside_root`, `missing_file`, `repeated`, `shared_path`, `single_file`, and the overridable `much_smaller`, `fewer_pages` governed by
`src.min_page_pct`); file signatures (dev, inode, size, mtime, ctime) detect changes between preview and apply; the signed preview token
expires after 15 minutes; apply runs in the background with progress, one rescan per series, and holds the pipeline job's lock so no run moves files meanwhile (Combine does the same). **Recheck** per series;
a file deleted by hand is dropped on the next check. **Auto-resolve** (`dc.auto_resolve`, via the engine's `after_move` hook): same rules at move time.
**Trash**: list, restore, purge; job `dc-trash` hourly purges after `dc.trash_retention_days`. **Digest**: job `dc-digest` (10 min) sends the weekly ntfy digest through the
outbox (`dc.notify_*`).

### 9.2 Collections (`tools/collections*.py`)

Rules `{name, keywords[], fields[genres,tags,name,author,status,age_rating,library], match contains|exact|regex, collection_id, enabled, remove_stale}` in
`collection_rules`; members a rule added in `collection_members`; history (last 50) in `collection_runs`. Run modes: scheduled (job `collections`, gate every
10 min, `col.interval_hours`, `col.enabled`), manual, dry-run, single rule. Options: `col.library_ids` (ids of the libraries table), `col.first_match_only`, `col.topic`.
Only series a rule itself added are removed. Regex patterns and haystacks are length-capped.

### 9.3 CBZ editor (`tools/cbz*.py`, `archive.py`)

Upload to `<data>/cbz-scratch` (wiped on first use after a start), view/edit ComicInfo v2.1 fields, **bulk operations** (max 20 ops, 2000 files): *set*, *number*, *regex
replace*, preview diff, download one file or a zip. Archives are untrusted: no extraction to disk, path checks, entry/size caps, ComicInfo size cap, `cbz.max_upload_mb`.

### 9.3b Combine CBZ (`tools/combine*.py`)

Name-based detection of split chapters (`1.1`/`1.2`, `1a`/`1b`, `1 Part 1`/`1 Part 2`; max 12 parts, 4000 pages, depth 3), page counts only for candidates, manual mode. Merge:
re-check signatures, write a temporary archive, verify (CRCs, page count and order, ComicInfo Number/PageCount), link into place without overwriting, parts to the
shared trash (all-or-nothing), rescan Kavita through `ScanBatch`, carry read progress. State is in memory; every apply re-checks the files.

### 9.4 Missing (`tools/missing*.py`)

Job `missing` (gate every 10 min, runs every `miss.interval_hours`, and **Check now**) scans manga libraries (`miss.library_ids` or all enabled) with 6 concurrent
Kavita calls; `find_missing` = whole chapter numbers absent between lowest and highest (decimals, chapter 0, volume-only and specials ignored; a ranged file
covers its range). Cached in `tool_state` (`miss`); per-series ignore; failed series keep their previous result.

### 9.5 Workflow tab (`tools/workflow*.py`)

Graph of the real pipeline (three stages: collect, land, later), last run, guard state, outbox depth. Editable node settings (`OVERRIDES`, validated ranges, *Reset*)
and **extra steps** (`tool_state` `workflow`):

| Step | Anchors | Action |
|---|---|---|
| Skip category | before_move | leave a category or library alone |
| Webhook | after_move, after_run | POST JSON `{anchor, title, category, chapters, count, new, destination, doubles_resolved}` (after_run: `moved, new, chapters, titles, skipped, errors`) |
| Extra notification | after_move, after_run | ntfy message via the outbox with `{placeholders}` |
| Run command | after_move, after_run | `shlex`-split, no shell, `MM_*` environment variables, 30 s timeout |

Every step run/edit/toggle/delete/reset writes an `audit_log` row, shown on the tab; a failing step never stops a move.

### 9.6 Settings, health and backup (`ui/settings_page.py`, `ui/health.py`, `ui/backup_page.py`, `services/backup.py`)

Settings groups and tests as in section 3; status cards (`kavita`, `suwayomi`, `ntfy`, `discord`, `db`, `paths`) run the same checks as the guard. **ConnectionGuard**
(`pipeline/guard.py`): per-job requirements (`pipeline`: suwayomi, kavita, paths; `pipeline-followup`: kavita, suwayomi; `intake`: kavita; `outbox`: none), 20 s cache, 5 s
timeout; scheduled jobs pause while a required connection is down. Backup: JSON `format manga-manager-backup` version 1 (settings, aliases, hidden titles,
libraries), validated all-or-nothing, preview mode, folders missing here -> library imported disabled. `import-v3` (README, "Migrating from 3.6.3") runs in one transaction;
a dry run rolls back.

---

## 10. Background jobs and schedules

| Job | Interval / trigger | Notes |
|---|---|---|
| `pipeline` | gate tick 60 s; runs every `run.interval_minutes` (15) | guard: suwayomi, kavita, folders; manual runs bypass the gate |
| `pipeline-followup` | 120 s | idle (no row, no API call) when nothing pending |
| `outbox` | 60 s | idle when nothing due or in quiet hours |
| `intake` | 60 s | idle when no intake folder has a settled file |
| `alias-sync` | 600 s, after saving category settings | needs Suwayomi |
| `dc-scan` | gate tick 60 s; every `dc.scan_interval_minutes` (15) | needs Kavita |
| `dc-trash` | 3600 s | purge expired trash |
| `dc-digest` | 600 s | weekly digest check |
| `missing` | tick 600 s; every `miss.interval_hours` (6) | needs Kavita |
| `collections` | tick 600 s; every `col.interval_hours` (24) | needs Kavita |
| `refresh-series-cache` | manual (`POST /api/jobs/refresh-series-cache/run`) | clears and warms the shared cache |

Cache TTLs: series/library answers `cache.series_ttl_seconds` (60), Kavita covers 1 h. `JobRunner` records every non-idle run in `runs` (status, message, details) and shows
state through `GET /api/jobs` and `/api/jobs/runs`.

---

## 11. Data stores

**PostgreSQL, schema `mm4`** (Alembic 0001 initial, 0002 pipeline, 0003 intake, 0004 tools, 0005 collections, 0006 ignored items): `libraries`, `settings` (also holds the
signing secret under `_ui.session_secret`), `users`, `aliases`, `alias_hidden`, `runs`, `updates`, `ignored_items`, `chapter_sources`, `cover_uploads`, `trash`, `outbox`, `carries`,
`tool_state(namespace,key,value)` (`dc`, `miss`, `workflow`), `audit_log`, `collection_rules`, `collection_members`, `collection_runs`.
**Files**: `/data` — `trash/<timestamp>/`, `cbz-scratch/`; `/config` — `frames/` (and `config.yml` for the import only). Logs go to stdout. The 3.x tables in `public` are never written.

---

## 12. Tests

`tests/` (27 modules, the 3.x suite for the legacy code) and `tests/v4/` (34 modules: API, UI pages, settings, migrations, importer, pipeline, intake/AO3, outbox, tools, toolkit);
835 tests pass and 18 are skipped at 4.0.0, against PostgreSQL (`TEST_DATABASE_URL`). `tests/v4` creates a throwaway schema per session; with pytest-xdist (`-n auto --dist loadfile`) each worker gets its own database.
Run with `docker compose -f dev/compose.test.yml --profile test run --rm tests`; CI runs the same suite and the image publish waits for it. Kavita and Suwayomi are mocked with `httpx.MockTransport`;
`dev/setup_stack.py` builds a real stack for manual checks.

---

## 13. Observations: optimisations and ideas — status in 4.0.0

Numbers are those of the 3.6.3 analysis. **Delivered in 4.0.0** (details in `docs/OPTIMISATIONS.md`):

| # | Item | Status |
|---|---|---|
| 1 | folder activity `rglob` on NAS | delivered: `scandir` + mtime cache |
| 2 | repeated full `all_series` | delivered: one shared TTL cache |
| 6 | blocking scan waits hold the run | delivered: follow-up job |
| 7 | idle run rebuilds indexes | delivered: idle fast path |
| 9, 10 | non-atomic move / series-name rewrite | delivered: temp name + replace, verified single-pass rewrite |
| 11 | read progress lost on crash | delivered: `carries` table |
| 13 | one offline connection pauses all | delivered: per-job requirements |
| 14 | no notification retry | delivered: outbox with backoff |
| 15 | secrets in files | delivered: secrets live in the database, write-only, never exported (the API still returns them, see the roadmap) |
| 16 | audit of command steps | delivered: `audit_log` |
| 20 | digest, quiet hours | delivered |
| 21 | undo last move, re-run | delivered |
| 22 | auto-resolve doubles at move time | delivered (`dc.auto_resolve`) |
| 24 | collections by more fields, regex, remove stale | delivered |
| 26 | multi-user levels | partly: `viewer` / `admin`; no API tokens, no user management page |
| 29 | export/import, simulate next run | delivered |
| - | signed cover links, intake, Combine CBZ, per-job guard, per-library notify topic | new in 4.0.0 |

**Still open**
- 3, 8: incremental Missing / Collections / Doubles checks (Kavita `lastChapterAdded` or "series the pipeline just touched") instead of one call per series.
- 4: remember "no Suwayomi counterpart" for covers until the Suwayomi library changes (the step logs the unmatched count each pass).
- 5: cache archive page counts (`preferred.count_pages` opens archives per conflicting chapter).
- 12: the bulk Doubles batch is not resumable after a restart.
- 17: dashboard widgets (chapters per week, per-source reliability, Kavita wait per run).
- 18, 19: Suwayomi actions from Missing; per-series ignore *ranges* and a gap-age.
- 23: official-source discovery (suggest Suwayomi titles that look like the official version of a "No official yet" manga).
- 25: metrics endpoint / push monitor.
- 26: API tokens, user management page.
- 27, 28: per-series cover refresh, saved CBZ bulk templates, writing the edited file into a library.

Nothing in this list was benchmarked against a production-size library.
