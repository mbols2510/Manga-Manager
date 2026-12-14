# Manga Manager 3.6.3 — functions and workflows (reference for optimisation / new features)

Generated from a read of the source in `manga_manager/`, `docs/`, `config/config.yml` and `compose.yaml`.
Line counts are approximate; "(#nn)" are the issue numbers used in code comments.

---

## 1. What it is

A single Python container (Flask + Waitress, psycopg/PostgreSQL, requests) that glues **Suwayomi** (downloader) to **Kavita** (reader) and replaces four standalone apps (Move Manga, Double Chapters, Collection Management, CBZ ComicInfo editor).

```
Suwayomi downloads (.cbz) ──► Manga Manager ──► Kavita libraries (/manga/Regular|Adult|Hentai, /books/...)
        │                         │  ├─ ntfy / Discord notifications
        │                         │  ├─ PostgreSQL (history, aliases, kv state, settings)
        │                         │  └─ web dashboard + PWA (8080)
        └─ GraphQL + thumbnails ──┘
```

### Module map

| Area | Files | Role |
|---|---|---|
| Entry / wiring | `__main__.py`, `context.py`, `config.py`, `settings.py`, `db.py` | CLI, build objects, config + DB-backed settings |
| Core pipeline | `pipeline.py`, `scheduler.py`, `preferred.py`, `progress.py`, `alias_sync.py`, `kavita_scans.py`, `covers.py`, `comicinfo.py` | The move-scan-notify-cover run |
| Clients | `kavita.py`, `suwayomi.py` | API wrappers + title matching indexes |
| Notifications | `notifier.py`, `discord.py`, `notify.py` | ntfy per-manga, Discord cards, generic ntfy publish |
| Light novels | `novels.py` | epub intake |
| Web | `web.py`, `core_routes.py`, `auth.py`, `frames.py`, `image_cache.py`, templates/static | Dashboard, login, Settings, PWA |
| Tabs (plugins) | `tools/double_chapters.py`, `double_bulk.py`, `collections.py`, `cbz.py`, `cbz_comicinfo.py`, `missing_chapters.py`, `workflow.py` (+ `workflow.py` core) | Each exposes `init(ctx) -> Blueprint`, registers Settings and background jobs |
| Infra | `jobs.py`, `guard.py`, `history.py`, `legacy.py` | Job runner, connection guard, history store, legacy import |

---

## 2. Startup, CLI and process model

**CLI** (`python -m manga_manager <cmd>`): `serve` (default) · `run-once` (one pipeline run, exit) · `check` (read-only test of config and connections, matching report) · `hash-password` · `import-legacy --move-manga --double-chapters --collections`. Flags: `-c config`, `--dry-run`, `--version`.

**Container** (`docker/entrypoint.sh`): refuses PUID/PGID 0, creates `/data` `/config`, copies `config.example.yml`, chowns, drops privileges with `setpriv`, runs the app.

**`serve` sequence**
1. Load `config.yml` (+ `${ENV}` substitution), connect to Postgres with retry (`Database.wait_for`), create schema, let saved Settings override config/.env (`Settings.apply_to_config`).
2. Build Suwayomi/Kavita clients, `History`, `CoverStore`, notifier group (ntfy + optional Discord), `make_pipeline()`.
3. Build `AppContext` (cfg, db, settings, jobs, extras), `ConnectionGuard`, gate for jobs.
4. Prune old dashboard updates; create `Scheduler` (interval, file lock, `configured` check, guard gate).
5. Safety: refuses to start with web login off on a non-loopback address unless `WEB_INSECURE_NO_AUTH=1`.
6. Install frame images, build Flask app (`create_app`), load all tool blueprints, start scheduler + job runner, serve on 8 Waitress threads. SIGTERM/SIGINT stop scheduler and jobs.

**Concurrency primitives**: in-process `RunLock` + cross-process `run.lock` file (`fcntl`) so two Manga Manager processes never move files simultaneously; per-tool `threading.Lock`s; job runner = one daemon thread per job.

---

## 3. Configuration layers (precedence, high → low)

1. **Workflow tab overrides** (kv `workflow`): interval, settle time, wait-for-whole-manga, download-queue check, align series name, preferred sources on/off, scan delay, bulk scan on/threshold, covers on; plus the whole **libraries table** and **extra steps**.
2. **Settings page** (DB `settings`): Kavita/Suwayomi/ntfy/Discord/NAS/guard + every tool's options. Secrets are write-only. Some need a restart (`/api/settings/restart`).
3. **config.yml** (with `${VAR}`) and `.env`.
4. Built-in defaults.

Notable config keys: `schedule.interval_minutes`, `paths.*` (`settle_seconds`, `wait_for_whole_manga`, `extensions`), `suwayomi.{official_library,no_official_categories,check_download_queue}`, `kavita.{align_series_name,new_series_timeout,scan_delay,scan_bulk_*,scan_poll_interval,scan_wait_timeout}`, `libraries[]` (category prefix → Kavita library id → path), `aliases`, `covers.*`, `ntfy.*`, `novels.*`, `web.*` (auth, blur/mature categories, proxy, keep_days), `dry_run`, `log_level`.

---

## 4. Core workflow: one pipeline run (`Pipeline.run`)

Triggered by the scheduler (default every 10 min), the dashboard "Check for downloads" button (`POST /api/run`), or `run-once`. Skipped while the connection guard reports something offline (manual runs bypass the guard).

### 4.1 Run phases

| # | Phase | Details |
|---|---|---|
| 0 | Gate / lock | `configured()` check → guard check (scheduled only) → in-process lock → file lock → `runs` row started |
| 1 | Refresh state | `refresh_aliases` (dashboard aliases → config), `refresh_workflow` (apply Workflow overrides), `prune_history` (`web.keep_days`) |
| 2 | Load indexes | `SuwayomiIndex` (GraphQL library with categories) and `KavitaIndex` (`/api/Series/all-v2`) |
| 3 | Alias sync | Auto-add official-category manga (pending alias, nothing moved) and "No official yet" manga (still processed) |
| 4 | Download queue | Suwayomi `downloadStatus` → manga still `QUEUED/DOWNLOADING` wait (falls back to folder timer if query fails) |
| 5 | Per-folder processing | For every `<downloads>/<source>/<manga>/` → see 4.2 |
| 6 | Scans | `ScanCoordinator` sends Kavita scans one at a time (4.4) |
| 7 | Wait for new series | Poll Kavita every 15 s up to `new_series_timeout` (300 s) until new series appear; link `kavita_series_id` to history |
| 8 | Read progress | `progress.restore` re-applies read state to replacing/overwritten chapters (4.5) |
| 9 | Notify | ntfy + Discord per manga, paced 10 s apart |
| 10 | Covers | Wait for scans to finish, then upload Suwayomi covers to unlocked Kavita series (4.6) |
| 11 | Novels | Optional epub step (section 7) |
| 12 | After-run steps | Workflow `after_run` steps (webhook / ntfy / command) |
| 13 | Record | `runs` row finished (`ok` / `warning` / `error`, summary, first 5 errors) |

Per-manga errors never stop the run; every optional stage is wrapped so a failure is logged and collected into `RunResult.errors`.

### 4.2 Per-folder decision tree (`_process_folder`)

1. **Still downloading?** (`wait_for_whole_manga`) — anything in the folder (chapters, temp files) modified < `settle_seconds` ago → *waiting*.
2. **Ready files** — `.cbz` older than `settle_seconds`.
3. **Identify manga** — read `ComicInfo.xml` of first file; match Suwayomi manga by exact `<Series>`, exact folder name, then loose-normalised (case/accents/punctuation ignored, CJK kept); ties broken by same source folder. No match → *skipped*.
4. **Pending alias?** (official category, Kavita source empty) → *skipped*, files stay.
5. **In Suwayomi download queue?** → *waiting*.
6. **Library** — category → library by case-insensitive **prefix** match. None → *skipped*.
7. **Workflow `skip_category` step?** → *skipped*.
8. **Find Kavita series** in that library by alias → Suwayomi title → ComicInfo series → folder name; matches name/original name/localized name (exact, loose), then with bracket decorations stripped (`(Official)`, `[Digital]`, `〘Official〙`, `【Mature】`), only accepted if unambiguous.
9. **Destination** = the folder Kavita already uses (never split a series), else the download folder name.
10. **Classify chapters**: *new*, *replaced* (same file name exists, overwritten), *duplicate* (same chapter number under another file name; both kept).
11. **Preferred-source plan** (section 5) may add replaced chapters, trash old files, or drop incoming files. If everything is dropped → cleanup, *skipped*.
12. **Carry read progress** for same-name overwrites whose page count changed.
13. **Move files** (`shutil.move`, overwriting same name), record source ranks, remove empty download folder.
14. **Align `<Series>`** in moved chapters to Kavita's name (atomic archive rebuild) when the source renamed the manga.
15. **Optional** `cover.png` written into the series folder.
16. **History row** (dashboard update) + `after_move` workflow steps.

`--dry-run` logs every would-be action and changes nothing (no move, scan, upload, DB write).

### 4.3 Matching helpers (`comicinfo.py`, `suwayomi.py`, `kavita.py`)

`read_comicinfo`, `chapter_label` (full) / `chapter_label_fast` (filename-only), `chapter_key`, `chapter_sort_key`, `normalize_title`, `stripped_title`, `set_series_name`; `SuwayomiIndex.match/find`; `KavitaIndex.find(library, *titles, folder_name=)`.

### 4.4 Kavita scan coordination (`kavita_scans.py`)

- Requests are **collected**, deduplicated, then flushed one at a time, `scan_delay` (10 s) apart.
- Before each scan waits until Kavita is idle (`/api/Server/is-task-running` for ScanSeries/ScanLibrary/ScanLibraries/ScanFolder, plus `/api/Server/activity` when available); polls every 15 s, gives up after 1800 s and scans anyway; API errors treated as "unknown" and retried.
- New series ⇒ library scan; existing ⇒ series scan. A library scan supersedes that library's series scans.
- **Bulk mode** (`scan_bulk_enabled`, currently **on** with threshold 5): > threshold distinct updated series in one library ⇒ one library scan. Libraries processed smallest first.

### 4.5 Read-progress preservation (`progress.py`)

`snapshot` (before replace) → `restore` (after scan): fully read stays fully read, partially read mapped proportionally (`target_page`), unread untouched; waits for Kavita scans first, then polls for the new chapter id. Uses `/api/Reader/mark-multiple-read` and the progress endpoint.

### 4.6 Cover sync

For every series in a configured library whose cover is **not locked** and that matches a Suwayomi manga: read the original thumbnail from Suwayomi's `Thumbnails/<id>.*` (type sniffed from bytes; API fallback only if missing), upload via two-step `upload-by-file` + `Upload/series` (base64 fallback for Kavita < 0.9.1), then **lock** it. With `covers.lock: false`, uploads are tracked in `cover_uploads` and repeated only when the image mtime changes. Optional `cover.png` file writing for other readers.

### 4.7 Reprocess an alias (`reprocess_alias`, #16)

After adding an alias, moves chapters previously filed under the Suwayomi name into the Kavita series folder (preview with `apply=False`): finds source folders from history `destination`s and name-matching folders, applies the preferred-source plan, carries progress, aligns series name, retargets history rows, triggers a library scan.

### 4.8 Notifications

- **ntfy** (`notifier.py`): fields `New`, `category`, `MangaTitle`, `Chapters` (+ counts) for the server-side `MangaUpdates` template; falls back to client-rendered text when a cover is attached. Cover as icon and/or large image (needs `web.public_url`), click-through to dashboard, 10 s pacing, chapter status text *(New)/(Replaced)/(Duplicate)*, separate novel wording/topic.
- **Discord** (`discord.py`): embed per manga — gold = new series, red = Adult/Hentai, green = regular; rows per status with chapter ranges; custom emoji; separate novels webhook.
- `NotifierGroup` fans out to both.
- `notify.publish` is the shared plain publisher for digests and workflow steps (byte-limited message truncation).

---

## 5. Preferred sources (official / uncensored) — `preferred.py`

- **Rank**: 0 normal, 1 official, 2 uncensored, 3 both. Detected from `(Official)` / `(Uncensored)` in the Suwayomi title (setting `src.auto_detect`) or set on an alias ("Source type").
- **`make_plan`**: for each incoming chapter and each existing file with the same `chapter_key`: higher rank ⇒ **replace** (old → shared trash); lower rank ⇒ **drop** incoming (→ trash); equal ⇒ keep both (shown as duplicate). If the preferred file has < `src.min_page_pct` (60 %) of the old page count ⇒ **flagged**, both kept.
- Ranks of existing files are stored per series dir in `source_ranks`.
- **Trash** is shared with the Doubles tab (kv `dc`/`trash`, folder `/data/double-chapters/trash/<timestamp>`), restorable until retention expires.
- **Preview** (`POST /api/aliases/preferred-preview`) shows what waiting downloads would replace.

---

## 6. Aliases and auto-aliases

| Feature | Behaviour |
|---|---|
| Dashboard alias | Suwayomi title → Kavita series name (+ source type), stored in DB, wins over `config.yml`; editing limited to admins/configured accounts |
| Official library | Manga in `suwayomi.official_library` (ADULT_OFFICIAL) get an alias with **empty** Kavita source ⇒ "pending": nothing is moved until set |
| No official yet | Manga in `no_official_categories` (ADULT, ADULT_COMPLETE) listed as to-do, still processed normally; leave the list when an alias is set; auto-removed if the manga leaves the category |
| Hide / unhide | Permanently hide a manga from the no-official list; Hidden tab restores |
| Set official version | Fills the Kavita field with the regular title (3.6.2) |
| Move chapters | `reprocess_alias` (4.7) |
| Suggestions | `/api/aliases/suggestions` — live Suwayomi titles, Kavita names, cover cards data (5 s cache) |

Aliases page: cover cards, badges *Aliased / Matched by name / Missing Kavita source / No alias*, tabs *All / Missing alias / Missing Kavita source / Done / Hidden*, search, lazy covers with blur/18+ badges.

---

## 7. Light novels (`novels.py`, optional, enabled in your config)

`<input>/<Series>/*.epub` → wait until folder quiet for `settle_seconds` → move (via `.part` temp + rename, so Kavita never sees half a file) to `<library path>/<Series>/` (reuses existing Kavita folder) → scan (library scan for new series, series scan otherwise) → record update + notify via its **own** ntfy topic / Discord webhook with the library label → `_link_series` attaches Kavita series ids later so the dashboard can show the Kavita cover. No aliases, no Suwayomi cover. Dashboard filter chips *Manga / Novels*.

---

## 8. Web dashboard and API (`web.py`, `core_routes.py`, `auth.py`)

### Pages
`/` Updates (cards, filter by category/new/updated/search, infinite paging, auto-refresh, spotlight with "Add alias") · `/aliases` · `/double-chapters` · `/collections` · `/cbz` · `/missing` · `/workflow` · `/settings` · `/login` `/signup` · `/offline`.

### API summary
| Group | Endpoints |
|---|---|
| Updates | `GET /api/updates`, `GET /api/status`, `POST /api/run` |
| Aliases | `GET/POST /api/aliases`, `/delete`, `/hide`, `/unhide`, `/reprocess`, `/preferred-preview`, `GET /suggestions` |
| Images | `/thumb/<id>.png` (signed `?s=`), `/kcover/<series>.png`, `/frame/<name>[/<n>]` |
| Settings | `/api/settings` (GET/POST), `/api/settings/restart`, `/api/health`, `/api/health/test-notification`, `/health` |
| PWA | `/manifest.webmanifest`, `/service-worker.js` |

### Security model
Session login (scrypt hashes, config users + optional sign-up with invite code; first sign-up becomes admin), **login rate limiter** (8 attempts / 15 min by user+IP), signed cover URLs, same-origin check on writes, SameSite cookie, `X-Action-Token` for the ntfy "Rescan" button, `ADMIN_ENDPOINTS` (settings, workflow writes, bulk/remediate double-chapter actions) admin-only, refuses open dashboard on a public interface.

### Presentation
Category frames (`frames.py`) drawn over mature covers (random per load), blur categories, 18+ badge; `ImageCache` (1 h disk cache, 2 concurrent upstream fetches) for proxied Kavita covers; PWA with a minimal service worker (no API/cover/account caching).

---

## 9. Tabs

### 9.1 Doubles (`tools/double_chapters.py`, `double_bulk.py`)
**Detect**: background job `dc-scan` (default every 15 min) walks Kavita series volumes/chapters of the configured libraries and flags chapters with > 1 file (optionally only if sizes differ). `enrich_chapter` adds mtime, official flag (`official` in file name), newest, largest.

**Fix one chapter** (`remediate`, admin): keep one file, move the others to the trash (safe-path check — must be inside the manga root, never touch outside), persist each move, drop chapter from results, then Kavita rescan by the caller and `reconcile_read_status` (re-mark read chapters whose page count changed).

**Bulk "Process all"** (`BulkProcessor`): preview every flagged chapter with default policy *official → else newest* (or Newest / Largest / per-file overrides); safety refusals (empty keep file, keep file < 50 % of a bigger copy, fewer pages than another copy, shared/duplicate paths, missing files, outside root); file **signature** (dev, inode, size, mtime, ctime) detects changes between preview and apply; preview fingerprint expires in 15 min; apply runs in background with progress, one rescan per affected series; blocks other DC writes and takes the shared file-operation lock.

**Trash**: list, restore, purge (single/many), auto-purge expired hourly (`dc-trash`, `dc.trash_retention_days`).

**Digest**: `dc-digest` job (every 10 min) sends the weekly ntfy digest on the chosen weekday/hour after a finished scan: grouped by library, chapter ranges, `+N new / −N fixed` vs last snapshot, priority/tags, buttons *Open dashboard* / *Rescan*. Test and preview endpoints.

**Settings**: library ids, scan interval, container manga root vs Kavita root (path mapping), retention days, require-different-size, digest on/day/hour/always.

### 9.2 Collections (`tools/collections.py`)
Rules `{name, keywords[], fields[genres,tags], match contains|exact, collection_id, enabled}` evaluated over Kavita series metadata (6 threads). Options: libraries (`5,6` by default), "first matching rule only", interval (24 h), ntfy topic. Run modes: scheduled, manual, dry-run, single rule. Adds only series not already in the collection; stores run history; notifies a summary. UI to browse Kavita collections / genres / tags, test the connection, edit rules. Default rules are the original n8n ones (Ranma, Inuyasha, My Hero Academia, HTTYD, Star Wars).

### 9.3 CBZ editor (`tools/cbz.py`, `cbz_comicinfo.py`)
Upload `.cbz` to a scratch folder (wiped at start), view/edit ComicInfo v2.1 fields (all simple fields), **bulk operations** (max 20 ops, 2000 files): *set* value, *number* (start/step/zero-pad in natural filename order), *regex replace*; preview diff; download single or zip. Archives treated as untrusted: no extraction to disk, path-safety checks, entry/size caps (zip-bomb guard), 2 MB ComicInfo cap, max upload setting (2 GB default).

### 9.4 Missing (`tools/missing_chapters.py`)
Job every 6 h (and "Check now") scans Kavita **manga** libraries (or configured ids), `find_missing` = whole chapter numbers absent between lowest and highest (decimals, chapter 0, volume-only and specials ignored; a ranged file covers its range). Results cached in kv `miss`; per-series ignore/un-ignore; ranges output; link from Updates page; failed series keep their previous result.

### 9.5 Workflow tab (`tools/workflow.py`, `workflow.py`)
Visual node graph of the real pipeline (schedule → queue → match → library → move → scan → notify → covers → novels, with alias sync etc.) showing last run and scheduler state. Editable: the override settings, the category→library→folder table (validated), and **extra steps**:

| Step | Anchors | Action |
|---|---|---|
| Skip category | before_move | leave a category alone |
| Webhook | after_move, after_run | POST JSON `{anchor, title, category, chapters, count, new, destination}` |
| Extra notification | after_move, after_run | ntfy to another topic with `{placeholders}` |
| Run command | after_move, after_run | `shlex`-split, no shell, `MM_*` env vars, 30 s timeout |

Reset button restores config.yml behaviour. Writes are admin-only.

### 9.6 Settings tab (`core_routes.py`, `guard.py`, `settings.py`)
Central settings (Kavita, Suwayomi, ntfy, Discord, NAS, guard, per tool), connection tests (DB, NAS ports, Kavita, Suwayomi, ntfy), test notification, job status, restart. **ConnectionGuard**: parallel checks (20 s cache, 5 s timeout); while anything configured is offline, scheduled runs/jobs pause; transitions logged to `activity`.

---

## 10. Background jobs and schedules

| Job | Interval | Notes |
|---|---|---|
| Pipeline run | 10 min (config) | gated by guard, run lock, optional run-on-start |
| `dc-scan` | 15 min | duplicate scan |
| `dc-trash` | 1 h (+ at start) | purge expired trash |
| `dc-digest` | 10 min (+ at start) | weekly digest check |
| `collections` | 24 h | rule run |
| `missing` | 6 h | gap check |
| Cache TTLs | alias suggestions 5 s, guard 20 s, Kavita covers 1 h, doubles covers 1 h | |

`JobRunner` (`jobs.py`): one thread per job, callable interval, optional `run_on_start`, status (last start/end/error), `trigger(name)`, global gate.

---

## 11. Data stores

**PostgreSQL**: `kv(namespace,key,value)` for tool state (`dc`: series/trash/meta, `col`: rules/history, `miss`: result/ignored, `workflow`: overrides/libraries/steps), `settings`, `activity` log, plus history tables (`updates`, `runs` (last 500), `cover_uploads`, `users`, `aliases` incl. watch/hidden flags, `source_ranks`).
**Files**: `/data` — `logs/` (midnight rotation, 14 days), `secret_key`, `run.lock`, `cbz-scratch/`, `double-chapters/{trash,covers}`; `/config` — `config.yml`, `frames/`. (`data/history.db` and `data/thumbnails` are legacy leftovers on this host.)

---

## 12. Tests

~20 test modules in `tests/` (pipeline, preferred, progress carry, kavita scans, cbz, collections, double chapters + bulk, missing, workflow, notifier text, discord, guard, image cache, PWA, novels, covers, aliases, versioned regressions v21–v27). Require a Postgres (`TEST_DATABASE_URL`). Docker image publish waits for tests.

---

## 13. Observations: candidate optimisations

Performance / efficiency
1. **`_last_activity` does `rglob("*")` + `stat` over every manga folder each run** (10 min). Large libraries on a NAS mount (SMB/NFS) make this expensive; could cache by top-level mtime, use `os.scandir`, or skip folders unchanged since last run.
2. **Full `all_series` (PageSize=0) fetched at the start, again after each new-series wait iteration (every 15 s), and by covers, Missing, Collections, Doubles and novels** separately. A small shared, short-TTL series cache in `KavitaClient` would cut most of these.
3. **Missing and Collections make one Kavita call per series** (6 threads). Could use incremental checks (only series changed since last run via Kavita `lastChapterAdded`/scan time), or trigger a series re-check from the pipeline when it moves chapters there.
4. **Cover step walks every unlocked series every run**. Cheap when all locked; but unmatched series are re-matched each run — could remember "no Suwayomi counterpart" until the Suwayomi library changes.
5. **`preferred.count_pages` opens zip archives** (incoming + old file) per conflicting chapter; and `_carry_overwritten` counts pages for every same-name overwrite. Cache page counts in `source_ranks`.
6. **Scan waiting is blocking** (`sleep` loops inside the run) — a long Kavita scan can hold the whole run (and the run lock) for up to 30 min + 5 min new-series wait. Could finish moves/notifications first and do progress/cover work in a deferred follow-up job.
7. `Pipeline.run` rebuilds the Suwayomi + Kavita indexes on every run even when no folder is ready. A "nothing to do" fast-path (check ready folders first, only then call the APIs) would make idle runs nearly free.
8. Doubles scan (15 min) rescans every series' volumes; could scan only series whose `lastChapterAdded` changed or that the pipeline just touched, with a full scan daily.

Reliability / robustness
9. Move step uses `shutil.move` + `unlink` of existing target: not atomic when crossing volumes; an interruption mid-move can lose the old chapter before the new one lands. Move to a temp name then `replace` (novels already does this).
10. `_align_series_name` rewrites the archive for every chapter, not recoverable if it fails midway; consider verifying and keeping the original until the swap succeeded.
11. A crashed run leaves `_carry` progress only in memory — read progress for replaced chapters is lost if the process dies between move and restore. Persist carries in the DB.
12. The bulk Doubles batch isn't resumable after a restart (documented); persist plan + progress.
13. Scheduled jobs gate on any single offline connection (e.g. ntfy down pauses file moves). Consider per-job requirements (moving needs Suwayomi+Kavita+NAS only; notifications could queue and retry).
14. **No notification retry/queue**: if ntfy/Discord fail, the update is only logged. An outbox table with retry would stop silent misses.

Security / hygiene (spotted while reading)
15. `config/config.yml` on this host contains the password **hash**, `secret_key` and `signup_code` in plain text, plus real internal URLs; `.env`, `..env.swp` and `.compose.yaml.swp` editor swap files sit in the project folder (swap files can hold secrets). Prefer `${ENV}` / the DB-backed settings and delete the `.swp` files.
16. Workflow "Run command" steps run arbitrary commands in the container (admin-only, no shell, 30 s timeout) — appropriate but worth an audit log entry per execution.

New function ideas
17. **Dashboard widgets**: chapters per day/week chart, per-source reliability, time spent waiting on Kavita per run (data already in `runs`/`activity`).
18. **Suwayomi actions from Missing**: "search / download missing chapters" via Suwayomi GraphQL (explicitly a non-goal in the 3.4.0 design, now feasible); notifications when a gap appears or is filled.
19. **Per-series missing-chapter ignore ranges** and a "gap since last chapter" age (series that are simply caught up vs. truly broken).
20. **Notification digest mode**: batch many updates into one ntfy/Discord message after bulk imports instead of N messages 10 s apart; quiet hours.
21. **Undo last move** (use `updates.destination` + trash) and "re-run this chapter" from the Updates card.
22. **Auto-resolve doubles at move time** when a duplicate is detected in the pipeline (policy: official → newest) instead of waiting for the next scan and digest.
23. **Official-source discovery**: suggest Suwayomi titles that look like an official/uncensored version of a "No official yet" manga (title similarity), one-click alias.
24. **Collections by more fields** (author, publication status, age rating, library) and `regex` match; remove-from-collection when a rule stops matching.
25. **Health/metrics endpoint** (Prometheus) for last run duration, moved count, queue depth, guard state, plus Uptime Kuma push monitor (you already run `uptimekuma`).
26. **Multi-user permission levels** (viewer / editor / admin) beyond "admin = first signup / config user"; API tokens for automation instead of the single `X-Action-Token`.
27. **Cover refresh** action per series (unlock + re-upload) from the dashboard instead of unlocking in Kavita.
28. **Batch CBZ templates** (save/replay bulk op lists) and writing the edited file straight into a library folder + scan.
29. **Export/import of all settings and aliases** (backup/restore beyond DB dump), and a dry-run "simulate next run" page showing exactly which folders would be moved/skipped and why (the preview machinery in `_process_folder(preview=True)` already exists).
