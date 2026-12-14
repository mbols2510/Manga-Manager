# Changelog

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
