# Changelog

## 5.3.3 - 2026-12-27

### Fixed
- Times on the Suwayomi, Tools and settings pages were shown in UTC. They now use the container `TZ`.

## 5.3.2 - 2026-12-27

### Changed
- Suwayomi scans start on clock times (container `TZ`): every 6 hours is 00:00, 06:00, 12:00 and 18:00. Before, the
  hours counted from the end of the last scan, so the start crept later each day. A scan you start by hand shortly
  before such a time no longer postpones the scheduled one.

## 5.3.1 - 2026-12-27

### Fixed
- Covers: **Choose manga** opened its search box at the top of the page, out of sight. It now opens in a dialog.
- Suwayomi thumbnails saved as AVIF are shown and used again.
- Updates: the counters and the newest-series card refresh by themselves too, and news that arrives while you are
  scrolled down shows once you are back at the top.

## 5.3.0 - 2026-12-27

### Added
- A brand-new series now waits for you. Updates shows it with its cover: **Approve** files it into Kavita, **No, already
  in Kavita** lets you pick the existing series and saves an alias. Downloads keep running meanwhile. Setting
  "Ask before adding a new series" (on by default, manga only).
- Suwayomi page with tabs. **Scans**: Manga Manager runs the library update every N hours or on demand (whole library,
  one source, one manga), follows Suwayomi's category and skip rules, and queues the new chapters Kavita lacks.
  **Sources**: switch a source off, scan it, update its extension; a source that fails 3 scans in a row is paused.
  **Downloads**: start, stop, clear, retry, reorder. **Categories**: include or exclude from scans and downloads.
- Covers: choose a manga from search results with their covers.

### Changed
- Scheduled scans are off until you switch them on. Switching them on turns off Suwayomi's own update timer and
  auto-download; switching them off puts them back.

## 5.2.1 - 2026-12-27

### Fixed
- An alias now wins over a Kavita series that carries the Suwayomi title, such as one created by a chapter imported
  before the alias was saved.

## 5.2.0 - 2026-12-27

### Added
- Tools > Covers: see, change and unhook which Suwayomi manga gives each Kavita series its cover. Series whose cover
  Manga Manager set before are refreshed every 30 days; others can be switched on. Setting "Refresh covers monthly".
- Official upgrades also watch Mangago and Comix, and read an `[Official ...]` tag in the chapter name. A chapter is
  queued when any non-official chapter with the same number exists. Already missed chapters are only recorded.

### Changed
- When a series matches both a normal and an official Suwayomi entry, the automatic cover is the normal one.

## 5.1.3 - 2026-12-23

### Security
- A flood of logins from changing addresses no longer queues unlimited password checks: beyond 32 waiting, only home and
  known addresses are checked. IPv6 addresses count by their /64.
- An access token with a stray newline is no longer quoted in the error viewers can read; surrounding whitespace is
  trimmed from it.

### Fixed
- A NUL byte in a notification server's error answer no longer blocks the queue.
- The home-address lookup keeps running after an unexpected error.

## 5.1.2 - 2026-12-23

### Added
- `MM_HOME_IP` also takes addresses and networks, comma separated (`auto,2001:db8:1200::/56`), so home devices that
  connect over IPv6 count as home for the login limit.

## 5.1.1 - 2026-12-23

### Security
- **The login limit now covers the API** (HTTP Basic), which had none, and parallel requests can no longer slip past it.
  A user name also gets at most 30 failures per 10 minutes across all addresses, and an address at most 30 across all
  names; an address that logged in before, and the home address (`MM_HOME_IP=auto`), are not held to those two limits.
- Password hashing no longer runs on the event loop, so a burst of logins cannot stall the app.
- **Changed default:** `X-Forwarded-*` is trusted from private network addresses only, no longer from anywhere. If your
  proxy has a public address, or a CDN sits in front, set `FORWARDED_ALLOW_IPS`.

### Fixed
- A database error (such as a PostgreSQL restart) no longer stops a scheduled job until the app is restarted.
- One notification that fails in an unexpected way no longer blocks the rest of the queue.

## 5.1.0 - 2026-12-23

### Added
- MangaUpdates tab: the manga's own cover (from Suwayomi) on every row, **Unlink** to remove a wrong link (it is not
  made again by itself), and a short explanation of what a link does and what to paste in the box.

## 5.0.2 - 2026-12-23

### Fixed
- **MangaUpdates tab: *This one*, *Link* and *Not on MangaUpdates* answered with an error 500.**

### Changed
- *Not on MangaUpdates* is now **Ignore**, on every row, with *Stop ignoring* on the Ignored tab. An ignored manga is not
  looked up and no status is written to Kavita for it.

## 5.0.1 - 2026-12-23

### Fixed
- **MangaUpdates: a manga with a title over 80 characters stopped the whole run.** Nothing was looked up and no status was
  written to Kavita. Long titles are now stored under a shortened key.

## 5.0.0 - 2026-12-23

### Removed
- **The 3.x code**: the Flask application, `serve-legacy`, `run-once`, `check`, `import-legacy`, `import-v3` and
  Settings > *Migrate from 3.x*, *Import from config.yml* on the Libraries page, `config.example.yml`, the
  `MANGA_MANAGER_CONFIG` variable and the Flask, waitress, requests, PyYAML and psycopg-pool dependencies.

### Upgrading
- Still on 3.x? Import with **4.5.0** first, then upgrade. An install that already runs 4.x needs no action: database,
  volumes and environment are unchanged. Cover frames stay in `/config/frames` (or `MM_FRAMES_DIR`). The 3.x tables in
  the `public` schema are left as they are.

## 4.5.0 - 2026-12-23

### Added
- **MangaUpdates** (Tools): every manga is looked up on MangaUpdates. Exact titles link themselves, the others wait for a
  pick on the tab. Requests are spaced at least 1.5 seconds apart, `Retry-After` is honoured and results are cached.
- **Publication status in Kavita** (Ongoing, Hiatus, Completed, Cancelled, Ended), from MangaUpdates, else Suwayomi. A
  status you locked in Kavita yourself is left alone. Settings > MangaUpdates switches the lookups or the writing off.
- **Why is it stale?** The Stale tab says whether a manga is finished, on hiatus, cancelled, or your sources are behind.
- **Source health:** an ntfy message when a source keeps failing to update in Suwayomi, and one when it works again.
  Failing sources are listed on the Deprecated tab.

### Changed
- **Each chapter is ranked, not only the manga title:** official > group > unofficial, read from the scanlator in the
  file name. The better file replaces the other before it reaches Kavita; between two equal files the newest wins and
  the old one goes to the trash. Both names must clearly say the same season, volume, number and part, and a file with
  less than half the pages never pushes out the other; when in doubt both are kept. *Preferred sources* off keeps both
  files as before.

## 4.4.8 - 2026-12-23

### Fixed
- **Official upgrades: the waiting period only applies to newly added series.** It counted from the moment the tool first
  recorded a series, so after enabling the tool every series waited, and chapters that became official in that time were
  never queued. It now counts from when the series was added to the Suwayomi library.

## 4.4.7 - 2026-12-22

- Links to a manga in Suwayomi open its public address: new setting *Public Suwayomi address* (or `SUWAYOMI_PUBLIC_URL`).
- CI: the lock files of Dependabot pull requests are regenerated automatically.

## 4.4.6 - 2026-12-22

### Added
- **Updates: progress of the sort job.** A bar with *12 of 40*, the current title and the step (Sorting, Kavita scan,
  Follow-up), and afterwards the result of the last sort (sorted, failed, finish time).
- **Suwayomi Library page.** Every in-library manga with cover, category and source, as a grid or compact list, filtered by
  library, source or deprecated sources only.
- **Tools > Deprecated.** Sources whose extension Suwayomi marks obsolete, or that are no longer installed, with their manga.
  A weekly ntfy report (Monday 09:00, only when something is found; adjustable under Settings).

### Changed
- **CBZ editor: files picked from a library are saved straight into it** (single and bulk edits), with a Kavita rescan. No
  download and manual copy any more. The old file goes to the trash.
- **CBZ editor: loading the page empties it**, so earlier selections do not linger. The browser warns about unsaved edits.
- Dependencies: fastapi 0.168.3, python-multipart 0.0.36.

### Fixed
- **Restoring a file the CBZ editor had replaced** failed with "A file already exists at the original location". Restore now
  swaps the two files, so the edited one stays restorable too. It also works for libraries that are not linked to Kavita.

## 4.4.5 - 2026-12-21

### Fixed
- **Combine series: the existing covers did not show in step 3.** The form swaps its answers into the result area, and the
  covers box (and the series list when it reloads) inherited that target. The covers appeared under "Check the result" instead
  of in step 3, and previewing or changing a series removed them, so no cover was ever selected. Both boxes now swap into
  themselves. The first existing cover is preselected, as 4.4.4 intended.

## 4.4.4 - 2026-12-21

### Fixed
- **Combine series: choosing the cover.** The preview did not check the cover, so **Combine** appeared and then refused with
  "a cover is required". The cover is now part of the preview: the plan names the chosen cover, and without one it says what to
  do and does not offer **Combine**. Step 3 shows the two options side by side (use an existing cover, or upload an image),
  the first existing cover is preselected, and the selected cover carries a check mark.

## 4.4.3 - 2026-12-21

### Fixed
- **Combine series: one-shots.** A series that holds a single file without a chapter number in its name or ComicInfo was refused
  ("no chapter number found"). Its only file is now chapter 1. A series with several unnumbered files is still refused.
- **EPUB repair no longer re-encodes images.** An image whose bytes do not match its extension (PNG data named `.jpeg`) used to be
  converted to a lossy JPEG. It is now renamed to its real extension and every reference (manifest, pages, styles) is updated,
  so the picture is not touched.
- **EPUB repair: cover id clash.** Kavita's EPUB reader matches `<meta name="cover" content="cover"/>` to a manifest id ignoring
  case. A book with both `id="Cover"` (a page) and `id="cover"` (the image) can make it pick the page and refuse the book
  ("Incorrect EPUB manifest: item with href ... is missing"). The page's id is renamed (`Cover` becomes `Cover-page`, and the
  reading order follows).

## 4.4.2 - 2026-12-21

### Added
- **Combine series** (CBZ tools). Join separate series into one new series. Each series you pick becomes one volume: you set
  its volume number, the chapters keep their own numbers. Series are picked from a library and shown with their covers. You name
  the new series (a new folder in the library) and choose its cover, either an uploaded image or one of the covers of the
  series you picked. Files become `Name Vol 01 Ch 001.cbz` with `Series`, `Volume` and `Number` written to ComicInfo. A
  preview lists every rename first; the originals go to Trash and can be restored.
- **EPUB repair in Media issues.** EPUB files that Kavita lists under Media Issues are repaired, by hand (**Fix now**) and in
  the automatic step after a move (`media.auto_fix`). Only the fixes a file needs are applied: repack with a valid structure
  (`mimetype` first and stored, a valid `container.xml`), malformed XHTML/XML, manifest, spine, table of contents and cover
  entries that point to missing files, and images that cannot be read. The original goes to Trash, the series is scanned again,
  and each file is tried once. A file with nothing wrong in its structure is left alone and reported.

### Changed
- **CBZ editor and Combine CBZ are one tool.** The CBZ tools page (`/tools/cbz`) has three modes: Edit pages, Combine parts and
  Combine series. The Combine CBZ tab is gone and `/tools/combine` redirects to `/tools/cbz?mode=parts`.

## 4.4.1 - 2026-12-19

### Changed
- **Reproducible image builds.** The `python:3.12-slim` base image is pinned by digest and the dependencies are installed from
  hashed lock files (`requirements.lock`, `pip install --require-hashes`), so two builds of one commit contain the same packages.
  CI and the test container install `requirements-dev.lock` (the same runtime versions plus the test tools). After editing a
  `requirements*.txt`, run `dev/update-locks.sh`; a CI job fails when the lock files are out of date.
- **Hardened `compose.yaml`.** The container drops all capabilities except `CHOWN`, `SETUID` and `SETGID` (the entrypoint needs
  them to switch to `PUID:PGID`), runs with a read-only root filesystem and a `/tmp` tmpfs. If you add volumes or paths the app
  writes to, mount them; everything the app uses (`/config`, `/data`, `/backups` and your library mounts) is already a volume.
- **Supply chain.** Published images carry an SBOM and build provenance attestations.
- **Dependabot** is configured: weekly, minor and patch updates grouped, a 3 day cooldown, and Python itself stays on 3.12.
- Dependencies updated: fastapi 0.168.1, uvicorn 0.58.0, python-multipart 0.0.34, psycopg 3.3.10, psycopg-pool 3.3.4,
  PyYAML 6.0.5 (limits base-60 integer parsing), beautifulsoup4 4.15.0.

## 4.4.0 - 2026-12-19

### Added
- **Media issues** (Tools tab and an automatic step after every move). Chapters Manga Manager just moved that Kavita lists
  under Media Issues (usually pages with an image extension Kavita does not support) are repaired: every page is re-saved as
  PNG (names and order kept), `ComicInfo.xml` is kept and other files are dropped. The original is kept in the trash, the series is
  scanned again (Kavita drops the entry of a file it can read), and a chapter that is still listed afterwards (or cannot be
  repaired) is tried only once and reported by ntfy. The tab lists the CBZ files currently in Media Issues and repairs them
  with **Fix now**. Settings: `media.auto_fix`, `media.notify`, `media.topic`.

### Fixed
- **Kavita 0.9.2: "is Kavita scanning?" always answered yes.** `/api/Server/activity` now also returns lists that are never
  empty (`upcoming`, `recentJobs`, `recentEntries`), which were read as pending scans. Every scan wait therefore ran into
  `kavita.scan_wait_timeout` (30 minutes) before scanning anyway, and read progress was restored late. Only `running`,
  `scheduled` and `scheduledFolderScans` count now. Checked against a live 0.9.2: a 200-chapter series scan is waited for
  in about 30 seconds.

## 4.3.1 - 2026-12-19

### Fixed
- Purging the trash by hand now removes the empty timestamp folders straight away. They were skipped because emptying a folder
  makes its modified time "now", which the 60-second guard read as a batch still being filled. The scheduled retention job keeps the guard.

## 4.3.0 - 2026-12-19

### Changed
- **New interface.** A shared dark design system across Updates, Libraries, Aliases, Settings and all nine tools, with a
  sidebar, a mobile navigation drawer and a refreshed login page. *Appearance* in the top bar switches between Royal
  purple and Classic dark (saved in the browser only). Ctrl+K / Cmd+K opens page search. Routes, forms, roles and
  chapter operations are unchanged; see `docs/INTERFACE.md`.
- **Updates is the home page.** `/` and the default after logging in now open Updates instead of Libraries.
- Updates: stat cards, and the filters are grouped into search, library, update type and media.
- Settings: section shortcuts, a "Find a setting" search, an *Advanced settings* section, and per-field error messages that
  keep what you typed (secrets are never echoed back).
- Doubles: each chapter compares its copies side by side with a recommended copy and the reason.
- Combine CBZ: manual merges pick files into an explicit, reorderable merge order. "Combine all ready groups" no longer
  includes a manual preview.
- CBZ editor: fields grouped into basics, credits and more ComicInfo fields.
- Workflow: a *Last run* summary above the pipeline diagram, which now collapses.

### Fixed
- The connection status cards on Settings logged an `htmx:evalDisallowedError` for every card on each load. They still
  refresh every minute, and skip it while the tab is hidden.

## 4.2.0 - 2026-12-19

### Added
- **Official tab** (Tools): queues the download of a chapter's official version for sources that publish it later, so
  Suwayomi's *Ignore re-uploaded chapters* can stay ON (an extension update no longer re-downloads every chapter).
  Safe by design: a manga is only recorded the first time it is seen, newly seen manga wait `upgrade.grace_days` (7),
  only chapters that became official afterwards qualify, at most `upgrade.max_per_run` (10) per run, manga with queued
  downloads are skipped, and only sources in `upgrade.sources` (default `MangaFire*`) are touched. Preview and Run now
  on the tab. Settings: `Official upgrades`.
- **Thumbnails tab** (Tools): moves cover files whose manga id Suwayomi no longer has to `/data/thumb-trash` (restorable,
  purged after `thumbs.keep_days`, 14). Ignores `@eaDir`/`Thumbs.db`, refuses when Suwayomi returns no ids or when more
  than `thumbs.max_percent` of the files would go. Weekly, plus Preview and Clean up now. Settings: `Thumbnail cleanup`.

## 4.1.1 - 2026-12-18

### Fixed
- Emptying the trash (or purging, restoring, or the retention job) now also removes the empty timestamp folders it leaves behind.
- The Stale tab no longer squeezes titles into a narrow column; each manga is one row with category chips.

## 4.1.0 - 2026-12-18

### Added
- **Stale tab** (Tools): manga in the Suwayomi categories you pick (default `REGULAR` and `ADULT`) with no new chapter for
  6 months. The same manga from several sources counts once (grouped by title, through Aliases), and every chapter's upload
  date is checked, not only the highest number, so a late official upload of an older chapter keeps a manga off the list.
  Settings: `Stale manga` (schedule, months, categories).
- **Weekly missing-chapters digest**, built like the doubles digest: own weekday, hour, topic (empty uses the doubles topic)
  and "send when nothing is missing"; lists the gaps per series and what is new since last week.
- **Scheduled backup**: the Backup JSON is written on a schedule (default daily at 03:00) to the backup folder
  (default `/backups`, new `BACKUP_DIR` volume in `compose.yaml`); the oldest files are deleted beyond `Keep this many
  backups` (default 14). Settings > Backup shows the files and has **Back up now**. Only files named
  `manga-manager-backup-*.json` are ever deleted.
- **CBZ editor**: pick files from a library (library, series folder, tick chapters), like Combine CBZ. **Save to library**
  replaces the original with the edited copy after you confirm; the old file goes to the trash and can be restored. It is
  refused when the library file changed after you picked it.

### Changed
- `ui.mature_categories` now also contains `*18+*` and `*+18*`, so a library such as "+18 Fanfiction" gets the 18+ badge and
  the cover frames like mature manga. An existing installation keeps its saved list: add the patterns under Settings.

## 4.0.0 - 2026-12-14

A rewrite of Manga Manager on FastAPI with async clients, SQLAlchemy/Alembic and server-rendered htmx pages. Data from
3.6.3 can be imported (README, "Migrating from 3.6.3").

Pre-releases folded into this entry: 4.0.0-rc1, rc2, rc3, rc4 and rc5. Nothing else changed between rc5 and 4.0.0
except the version number, the documentation and the help texts on the Settings page.

### Added

**Application**
- FastAPI app with async Kavita and Suwayomi clients that share one short-lived series cache; SQLAlchemy models and Alembic
  migrations in their own PostgreSQL schema (`mm4`, so a 3.x database can be shared); in-process job runner with a
  per-job lock and a `runs` table.
- Roles `admin` and `viewer`; session login with signed cookies, CSRF tokens and a login throttle; bootstrap admin from
  `ADMIN_USERNAME` / `ADMIN_PASSWORD` while there are no users; JSON API with HTTP Basic (`/api/...`, `/health`).
- **Libraries** table edited in the browser: rules are exact category names or globs, library types `manga`, `novel`, `fanfic`,
  a folder check (exists, writable, same mount as the downloads), a notification topic per library, switch off / delete.
  Discovery lists unmapped Kavita libraries and Suwayomi categories (with a nav badge) and an approve wizard pairs them;
  **Ignore** / **Stop ignoring** (the Suwayomi category `Default` starts out ignored); import of the `libraries:` section of a 3.x `config.yml`.
- **Settings** page: live status cards for Kavita, Suwayomi, ntfy, Discord, the database and the folders (version, answer
  time, error detail, re-checked every minute); every setting typed and validated; secrets write-only with an indication of
  where they come from; real **test message** / **test card** with readable HTTP errors (a 403 from ntfy names the missing
  token); notification queue status and **Retry failed**; environment fallbacks for notification variables.
- **Pipeline**: cheap `scandir` fast path (an idle run makes no API call), atomic moves (temp name, then replace), a
  restorable trash, **Undo** and **Re-run** per update, **Simulate next run**, read-progress carries persisted in the
  database, a deferred follow-up job (link new series, restore read progress, covers, alias/cover housekeeping), a
  per-job connection guard, parallel chapter moves (`pipeline.move_workers`), run timings in the log and the run result, a
  warning when downloads and a library are on different mounts.
- **Notifications**: an outbox table with retry and backoff (8 attempts, 1 to 60 minutes), digest mode, quiet hours, signed
  login-free cover links (`/thumb/<id>.png?s=...`, `/kcover/<id>.png?s=...`) for ntfy and Discord, separate novels
  destination, Discord emoji settings.
- **Updates**, **Aliases** (similar-series suggestions, scheduled `alias-sync` job, glob category lists, *No official yet*,
  *Missing Kavita source*, hide/unhide, reprocess), **Tools**: **Doubles** (auto-resolve at move time, exact refusal
  reasons, *Process anyway*, per-series Recheck, trash with retention, weekly digest), **Missing**, **CBZ editor**,
  **Collections** (author, status, age rating, library and name fields, regex, remove when stale, dry run, run history),
  **Combine CBZ** (parts such as x.1 / x.2 merged into one verified file), **Workflow** (graph of the real pipeline,
  editable settings, extra steps: skip category, webhook, notification, command; audit log).
- **Novels and fanfiction** intake: an intake folder per library; AO3 "Download > HTML" files saved by the AO3-track-reader
  userscript are converted to EPUB 3 with the metadata read from the HTML and a generated cover (the red AO3 / Calibre card,
  CJK-capable); the HTML original is deleted after conversion, unusable files go to `<intake>/.failed/`.
- **Backup/restore** of aliases, hidden titles, libraries and settings as JSON (secrets, users and history excluded), also
  `GET /api/backup/export` and `POST /api/backup/import?dry_run=true`.
- **`import-v3`** (CLI and Settings button): aliases, update history, runs, chapter sources, cover uploads, users, settings,
  libraries, novel libraries, Collections rules, Workflow steps and overrides, Missing ignore list; dry run, idempotent, never
  writes to the 3.x tables; notification variables, emoji, novels, mature/blur and official categories copied fill-only-if-empty.
- Decorative cover frames for the 18+ libraries (`/config/frames/<group>/`, `MM_FRAMES_DIR`), blur and 18+ badge by library name or glob.
- Installable web app (PWA) with a service worker that caches only public static files.
- Observability: `Server-Timing` header on every response, request timings in the log (`MM_SLOW_REQUEST_MS`), `LOG_LEVEL`,
  an event-loop watchdog, `FORWARDED_ALLOW_IPS` for proxy headers.
- Development: `dev/compose.test.yml` (Postgres, test runner, optional full stack with Kavita, Suwayomi, ntfy), `dev/setup_stack.py`,
  `dev/make_samples.py`, `dev/bench_move.py`, `dev/ui_preview.py`; tests run in parallel with pytest-xdist (a database per worker).

### Changed

- `python -m manga_manager` starts 4.x (`serve-v4`, also `serve`); the Docker `CMD` is `serve-v4`. The 3.x Flask code stays in
  the image only as `serve-legacy` (rollback), with `run-once`, `check`, `hash-password` and `import-legacy`.
- `config.yml` is no longer used: connections come from the environment, everything else from the database. It is only read by
  the 3.x import. `compose.yaml` and `.env.example` were rewritten for 4.x; `compose.yaml` passes `.env` to the container
  (`env_file`), which is why ntfy answered 403 after importing from 3.x when `NTFY_TOKEN` lived only in `.env`.
- Default run interval is 15 minutes; Kavita scans are one at a time and only while Kavita is idle (as in 3.x); category
  rules are case-insensitive globs (an exact name beats a glob) instead of prefixes; the Suwayomi downloads folder setting is
  the folder that holds the source folders (`.../downloads/mangas`, default `/suwayomi/downloads/mangas`).
- Moving an alias manga across two mounts copies and sets the Kavita series name in **one streaming pass** (pages copied as raw
  compressed bytes, only `ComicInfo.xml` rewritten, cheap verification): 85 synthetic 15 MB chapters 50 s -> 7 s on a local disk.
- `/aliases/suggestions` runs in a thread over a cached index with candidate pre-selection (100 aliases x 5000 series: about
  19 s -> 0.3 s cold); pages render without waiting for Kavita (stale-while-revalidate, 1.5 s cap); Kavita cover requests are
  limited to 4 at a time.
- Doubles page-share refusals follow *Settings > Preferred sources > Minimum page share* (0 = off) instead of a fixed rule.
- Mature and blur categories match by glob or name prefix (`adult*` also covers `ADULT_COMPLETE`); defaults `adult*, hentai*`
  and `hentai*`. Category lists accept globs.
- Saved settings apply without a restart (the config is rebuilt per run; the cache lifetime and the frame folders follow a save).
- Links to Kavita use the public address (`kavita.public_url`, then `KAVITA_PUBLIC_URL`, then the internal URL).
- Image: dependencies and fonts are prepared natively so the arm64 build runs no QEMU steps; `fonts-noto-cjk` and
  `fonts-dejavu-core` are installed; CI skips the test run for an already-tested release commit.

### Security
- `GET`/`PUT /api/settings` no longer return notification secrets (saved ones read back as `***`).

### Fixed

- Notification covers in Discord embeds and in the ntfy phone app (signed links built from *Dashboard link in messages*);
  novel and fanfiction covers; a request without session or valid signature gets a plain 404.
- Edit/dialog buttons (Libraries, CBZ editor, Collections, Workflow, Doubles) stopped working after the first use; the Aliases
  Edit form always starts clean.
- Doubles: a copy deleted by hand disappears on the next check (the disk wins; Kavita is asked to rescan); lists, trash and
  counters reload by themselves after a check or *Process all*; *Process all* also works for one series.
- The Tools tabs (CBZ editor, Collections, Combine) are always in the tab bar.
- The login page was unstyled behind a reverse proxy (an old 3.x service worker answered `/static/app.css` from its cache):
  the page carries its own styles, asset URLs are fingerprinted, the service worker installs even when one file fails.
- uvicorn trusts `X-Forwarded-*` from the proxy (`FORWARDED_ALLOW_IPS`).
- `NTFY_TOKEN`, `DISCORD_WEBHOOK_URL`, `NTFY_URL`, `NTFY_ENABLED`, `DISCORD_ENABLED`, the Discord emoji and the `NOVELS_*`
  variables are used when Settings holds no value.
- The generated EPUB cover of AO3 conversions is the red AO3 / Calibre card again (title and author band, CJK fonts installed).
- The Settings help texts now describe what each setting does and the real defaults.

### Removed

- The Flask UI, the single `X-Action-Token`, the SQLite `history.db` and `config.yml` as the place where libraries and
  options are configured (the 3.x code remains only for rollback and the importer).
- Dashboard sign-up page and invite code; accounts now come from the bootstrap admin or the 3.x import (there is no user
  management page yet).
- The `.converted` archive of AO3 HTML originals: the originals are deleted once the EPUB is in place.
- The 3.x scan caches (Doubles, Missing), the Doubles trash index, collection run history and the activity feed are not
  carried over by the importer.

### Migration notes

- Back up the database first (`pg_dump`). 4.x uses the schema `mm4` (`MM_DB_SCHEMA`) and never modifies the 3.x tables in
  `public`; rollback is stopping 4.x and starting the 3.6.3 image (`DROP SCHEMA mm4 CASCADE;` removes the 4.x data).
- Start 4.x with the same `DATABASE_URL`, the `/config` mount holding `config.yml` and the same `/manga`,
  `/suwayomi/downloads`, `/data` mounts, then run **Settings > Migrate from 3.x** (preview first) or
  `python -m manga_manager import-v3 [--dry-run]`.
- Put `KAVITA_URL`, `KAVITA_API_KEY`, `SUWAYOMI_*` (and `NTFY_TOKEN`, `DISCORD_WEBHOOK_URL` if you used them) in `.env`; the report
  lists them. Libraries whose folder is not visible from the container and Workflow command steps are imported switched off.
- 3.x category prefixes become globs (`Regular` -> `Regular*`). Set *Suwayomi downloads folder* to the `.../mangas` folder if it is not
  `/suwayomi/downloads/mangas`. Mount the download and library folders below one mount for instant moves (README, "Performance notes").
- The importer was tested with synthetic 3.x data, not against a production database.
