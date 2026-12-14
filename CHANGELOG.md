# Changelog

## 4.0.0-rc5 (pre-release)

### Faster
- Moving an alias manga across two mounts (for example `/suwayomi/downloads` and `/manga` bind-mounted separately from one NFS
  share) now copies and sets the Kavita series name in ONE streaming pass: pages are copied as raw compressed bytes, only
  `ComicInfo.xml` is rewritten, and the result gets a cheap check (central directory, entry sizes, the rewritten entry's CRC)
  instead of a rebuild plus a full `testzip`. 85 synthetic 15 MB chapters: 50 s -> 7 s on a local disk (`dev/bench_move.py`).
- Chapters of a manga are moved by `pipeline.move_workers` threads at once (default 4, Settings > Moving chapters).
- The run result and log carry timings (copy MB/s, align seconds, wall time, Kavita scan wait), and the app warns when the
  downloads and a library are on different mounts; mount the parent share once (README, docs/how-it-works.md).
- `/aliases/suggestions` ranked every pending alias against every Kavita series on the event loop (4+ s, stalling every other
  request). It runs in a thread over a cached index with candidate pre-selection (100 aliases x 5000 series: ~19 s -> 0.3 s
  cold, instant when nothing changed). A watchdog logs `Event loop was blocked for N s`.
- CI / publish: the arm64 image no longer builds under QEMU (dependencies and fonts are prepared natively), a release of an
  already-tested commit skips the test run, tests run in parallel (`pytest -n auto`, a database per worker), the amd64 image is
  smoke-tested once.

## 4.0.0-rc4 (pre-release)

### Fixed
- Notifications: covers in Discord embeds and in the ntfy phone app. Notifications now carry signed cover links
  (`/thumb/<id>.png?s=...`, `/kcover/<id>.png?s=...`, built from Settings > Notifications > Dashboard link in messages) that
  load without a login; unsigned requests without a session get a plain 404. Novel and fanfiction covers (Kavita) too.
- Doubles: the page-share refusals ("much smaller", "fewer pages") now follow Settings > Preferred sources > Minimum page share
  (0 = off) instead of a hard-coded rule; every refused chapter shows its exact reason, and an admin can tick "Process anyway"
  for the page-share ones (never for empty, missing, shared or out-of-folder files). Refusals are logged.
- Doubles: a copy you deleted by hand disappears on the next check even before Kavita rescans (the disk wins; Kavita is asked to
  rescan), and each series has a Recheck button.
- Edit/dialog buttons (Libraries, CBZ editor, Collections, Workflow, Doubles) stopped working after the first use: the swap
  style was inherited from the list and replaced the dialog's own container. Fixed in the markup and guarded in app.js. Aliases:
  every Edit starts from a clean form.
- Tools pages render without waiting for Kavita (stale-while-revalidate, 1.5 s cap), the Doubles trash and cover images load
  lazily, Kavita cover requests are limited to 4 at a time, request timings are logged (`Server-Timing`, `MM_SLOW_REQUEST_MS`).
- EPUB covers for AO3 conversions are the old red AO3 / Calibre card again (white logo, title and author band). The image now
  installs `fonts-noto-cjk` so CJK titles render.

## 4.0.0-rc3 (pre-release)

### Fixed
- Tools: the CBZ editor, Collections and Combine tabs are always in the tab bar (it used to probe the route table and they
  could vanish).
- Doubles: "Process all" also works for one series (button in the opened series); when it finishes the dialog closes by itself,
  a toast reports the result and the list reloads.
- Notifications: `NTFY_TOKEN`, `DISCORD_WEBHOOK_URL`, `NTFY_URL`, `NTFY_ENABLED`, `DISCORD_ENABLED`, the Discord emoji and the
  `NOVELS_*` variables are used when the Settings page holds no value (`compose.yaml` now passes `.env` to the container, the
  reason ntfy answered 403 after importing from 3.x). `import-v3` copies them too, fill-only-if-empty. New novels topic /
  server / webhook and emoji settings.
- Settings > Notifications: shows whether a token / webhook is set (and where it comes from), "Send a test message" / "Send a
  test card" post a real message and explain HTTP errors (403 names the missing token), and "Retry failed" requeues
  notifications that gave up after 8 attempts.
- Saved settings apply without a restart: audited every pipeline setting (the config is rebuilt per run); the series cache
  lifetime and the frame folders were the exceptions and now follow a save.
- Mature / blur categories match by glob or name prefix (`adult*`; a plain `Adult` also covers `ADULT_COMPLETE`); default is
  `adult*, hentai*`. `import-v3` merges 3.x `web.mature_categories` and `frame.categories`.
- Aliases: Set Kavita source / Add alias suggest similar Kavita series (decorations like (Official), (Uncensored), [Digital] are
  ignored, ranked by similarity, best match prefilled, library shown). A scheduled `alias-sync` job (every 10 minutes, and right
  after saving the category settings) fills Missing Kavita source / No official yet; the page shows what is tracked and warns
  when no Suwayomi category has the configured name. Category lists accept globs.

## 4.0.0-rc2 (pre-release)

### Fixed
- Doubles: the list, trash and counters reload by themselves when a check or "Process all" finishes (no manual refresh).
  Missing, Collections and Combine were checked: they already refresh.
- Login page was unstyled behind the reverse proxy (an old 3.x service worker answered `/static/app.css` from its cache).
  The login page now carries its own styles, asset URLs are fingerprinted (`?v=`), the service worker installs even when one
  file fails, and static files have proper cache headers. If a browser still shows the old look once, reload twice.
- uvicorn trusts `X-Forwarded-*` from the proxy (`FORWARDED_ALLOW_IPS`, default any address; narrow it to your proxy).
- Updates: links to Kavita use the public address (`kavita.public_url` setting, then `KAVITA_PUBLIC_URL`, then the internal URL).
  `import-v3` fills it from config.yml / `KAVITA_PUBLIC_URL` and can be re-run; it never overwrites an address saved in 4.x.
- Decorative cover frames of 3.x are back for the 18+ libraries (`config/frames/<library>/`, `MM_FRAMES_DIR`), random per cover.

### Added
- Libraries: Ignore / Stop ignoring for unmapped Kavita libraries and Suwayomi categories (migration 0006); the Suwayomi
  "Default" category starts out ignored.
- Settings: live status cards (Kavita, Suwayomi, ntfy, Discord, database, folders) with version, answer time and error detail,
  checked on load and every minute.

## 4.0.0-rc1 (pre-release)

A rewrite; 3.6.3 data can be imported (see README, "Migrating from 3.6.3").

### Added
- FastAPI + async Kavita/Suwayomi clients with a shared short-TTL series cache; SQLAlchemy models and Alembic migrations
  (own schema `mm4`, so a 3.x database can be shared).
- Libraries table edited in the UI, with discovery and an approve wizard for unmapped Kavita libraries and Suwayomi categories;
  library types manga, novel, fanfic; per-library notify topic.
- Roles admin/viewer, session login with CSRF, bootstrap admin from `ADMIN_USERNAME`/`ADMIN_PASSWORD`.
- Pipeline: idle fast-path, atomic moves, restorable trash, undo last move, simulate next run, persisted read-progress carries,
  deferred scan/cover follow-up, notification outbox with retry, digest mode and quiet hours.
- Tools: Doubles (auto-resolve), Collections (more fields, regex, remove stale), CBZ editor, Combine CBZ, Missing, Workflow, audit log.
- Novel and fanfiction intake (AO3 HTML to EPUB).
- Backup/restore of aliases, libraries and settings.
- `import-v3` (CLI and Settings button): aliases, history, runs, users, settings, libraries, tool state; dry run, idempotent,
  never writes to the 3.x tables.
- CI: Postgres service tests with `requirements-dev.txt`, image smoke test.

### Changed
- `python -m manga_manager` starts 4.x (`serve-v4`); the 3.x code stays available as `serve-legacy`. Docker `CMD` is `serve-v4`.
- `config.yml` is bootstrap/import only; connections come from the environment, everything else from the database.
- `compose.yaml` and `.env.example` rewritten for 4.x.

### Not carried over
- Scan caches (Doubles, Missing), the Doubles trash index, collection run history and the activity feed are not imported.
- The 3.x Flask UI and the single `X-Action-Token`.

### Verification
See the release notes for the test counts; the import was tested with synthetic 3.x data only, not against a production database.
