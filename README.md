# Manga Manager 4

One self-hosted dashboard for a Suwayomi to Kavita setup: it moves finished Suwayomi downloads into the right Kavita
library, scans, syncs covers and notifies you (ntfy, Discord). One container, one login, one PostgreSQL database.

## What is new in 4.0

Rewritten on FastAPI, async clients and SQLAlchemy/Alembic, with server-rendered htmx pages.

- **Everything is configured in the browser.** Libraries (Suwayomi category, Kavita library, folder, type) are a table you
  edit under **Libraries**. Unmapped Kavita libraries and Suwayomi categories are discovered and offered for approval.
  `config.yml` is no longer needed; it is only read by the 3.x import.
- **Roles:** `admin` and `viewer`. Viewers can look, admins can change things.
- **Safer moves:** atomic file moves, a restorable trash, **Undo last move**, a notification outbox that retries, read
  progress that survives a restart, **Simulate next run**.
- **Faster idle runs:** a cheap folder scan before any API call, one shared short-lived Kavita/Suwayomi series cache.
- **Tabs:** Updates, Aliases, Libraries, Doubles (with auto-resolve), Collections (author/status/age rating/library fields,
  regex, remove when stale), CBZ editor, **Combine CBZ** (x.1 / x.2 parts into one file), Missing, Workflow, Settings.
- **Novels and fanfiction:** an intake folder per library; AO3 HTML saved by the AO3-track-reader userscript is converted to EPUB.
- **Notification digest and quiet hours**, backup/restore of aliases, libraries and settings, audit log for commands and trash.
- **Migration from 3.x** with `import-v3` (CLI and Settings button), dry run included.

## Install

You need Docker with Compose and a PostgreSQL server.

```bash
mkdir manga-manager && cd manga-manager
curl -O https://raw.githubusercontent.com/mbols2510/Manga-Manager/main/compose.yaml
curl -o .env https://raw.githubusercontent.com/mbols2510/Manga-Manager/main/.env.example
$EDITOR .env          # DATABASE_URL, ADMIN_USERNAME/ADMIN_PASSWORD, KAVITA_*, SUWAYOMI_*, folders
docker compose up -d
```

Open `http://<host>:8080` and log in with the admin from `.env` (created only while the database has no users).
Tables are created in the schema `MM_DB_SCHEMA` (default `mm4`) on start. For a database that 3.x never used you may set
`MM_DB_SCHEMA=public`.

| Container path | Purpose |
|---|---|
| `/data` | trash, run state, logs |
| `/config` | optional `config.yml`, only read by the 3.x import |
| `/suwayomi/downloads` | Suwayomi's download folder |
| `/manga` | the Kavita library folders (keep them on the same *mount* as the downloads so moves are renames, see below) |
| `/novels` | optional intake folders for novels / fanfiction |

**Mount the share once.** `rename()` between two bind mounts fails with `EXDEV` even when both come from the same NFS/SMB
share, so every chapter is then *copied* over the network (and, for an alias, rewritten): 85 chapters of 15 MB took over five
minutes. Mount the parent folder once and put the downloads and the libraries below it, for example
`- /mnt/nas/books:/nas` with Suwayomi's downloads at `/nas/suwayomi/downloads` and Kavita's libraries at `/nas/manga`; set
*Settings > Suwayomi downloads folder* and the library folders to those paths. Moves are then instant renames. Manga Manager
checks this on every run that has chapters to move and logs a warning naming both mounts when they differ; the
*Libraries* page shows the same hint. Copies still work (one streaming pass, `pipeline.move_workers` chapters at a time),
they are just slower.

Environment: `DATABASE_URL` (or `POSTGRES_HOST/USER/PASSWORD/DB`), `MM_DB_SCHEMA`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`,
`KAVITA_URL`, `KAVITA_API_KEY`, `SUWAYOMI_URL`, `SUWAYOMI_USERNAME`, `SUWAYOMI_PASSWORD`, `MM_DATA_DIR`, `PUID`, `PGID`, `TZ`.
Health check: `GET /health`.

### Adding a library in the UI

1. **Settings > Connections**: press *Test* for Kavita and Suwayomi.
2. **Libraries**: unmapped Kavita libraries and Suwayomi categories are listed. *Approve* pairs a category with the Kavita
   library of the same name; or use *Add library* and fill in the category rule (a name, or a glob like `Regular*`), the Kavita
   library, the folder as this container sees it and the type (manga, novel, fanfic).
3. The folder is checked (exists, writable, same filesystem as the downloads). Notifications can have their own topic per library.

## Migrating from 3.6.3

3.x keeps its tables in the `public` schema; 4.x writes to its own schema (`mm4`) in the same database, so the old data is
never modified and rollback is trivial.

1. **Back up** the database (`pg_dump`) and keep your `config.yml`.
2. Stop the 3.x container. Start 4.x with the same `DATABASE_URL` (and the `/config` mount that holds the 3.x `config.yml`,
   and the same `/manga`, `/suwayomi/downloads`, `/data` mounts so paths stay valid). It creates the `mm4` tables and starts empty.
3. Log in (admin from `.env`), then either press **Settings > Migrate from 3.x** (tick *Preview only* first), or run:
   ```bash
   docker compose exec manga-manager python -m manga_manager import-v3 --dry-run
   docker compose exec manga-manager python -m manga_manager import-v3
   ```
4. Read the report: what was added, what was skipped (scan caches, activity feed, the Doubles trash index), and the
   `KAVITA_URL`, `SUWAYOMI_*` values to put in `.env` (secrets are not echoed). Libraries whose folder is not visible from the
   container are imported switched off. Workflow command steps are imported switched off until you review them.
5. Check **Libraries**, **Aliases**, **Settings**, then let a run happen (or use **Simulate next run**).

What is imported: aliases (source rank, "no official yet" entries, hidden titles), update history, the last 500 runs, chapter
sources, cover uploads, users (password hashes keep working; the first 3.x account and accounts from `config.yml` become admins, the
others viewers), settings, libraries from `config.yml` (a category such as `Regular` becomes the rule `Regular*`, which matches
what the old prefix match did), novel libraries, Collections rules, Workflow steps and overrides, the Missing ignore list.
Re-running adds nothing twice and never overwrites what you changed in 4.x.

### Rollback

Nothing in the 3.x tables changes. Stop 4.x and start the 3.6.3 image again with the old `compose.yaml`/`.env`/`config.yml`:
it carries on where it stopped. Anything done in 4.x after the import (new aliases, moves) is not copied back; the files
that 4.x moved stay where they are. To drop 4.x data entirely: `DROP SCHEMA mm4 CASCADE;`. You can also run the 3.x code from
the 4.x image with `serve-legacy`.

## Official and uncensored versions

Titles with `(Official)`, `(Uncensored)` or `(Official Uncensored)` are preferred sources; a chapter from a higher-ranked
source replaces the file Kavita has (the old file goes to the restorable trash), a lower-ranked one is dropped. Titles with a
different name get an **alias** with a source type. Manga in the categories `pipeline.no_official_categories` are listed as
*No official yet* (a to-do list, still processed normally) and manga in `pipeline.official_library` are added as pending
aliases whose Kavita series you pick. Switches live under **Settings**.

## Development

```bash
docker compose -f dev/compose.test.yml up -d postgres
docker compose -f dev/compose.test.yml --profile test run --rm tests
```

See [dev/README.md](dev/README.md), [docs/functions-and-workflows.md](docs/functions-and-workflows.md) (describes 3.6.3),
[docs/ROADMAP.md](docs/ROADMAP.md), [docs/OPTIMISATIONS.md](docs/OPTIMISATIONS.md) and [CHANGELOG.md](CHANGELOG.md).
Container: `python -m manga_manager` runs 4.x (`serve-v4`); `serve-legacy` runs the 3.x code.

## Install as an app (PWA)

Open the dashboard over HTTPS and use the browser's *Install app* / *Add to Home Screen*. Only public static files are cached;
account pages, covers and API responses never are.

## Credits

Combines Move Manga, Kavita Double Chapters, Kavita Collection Management and CBZ ComicInfo Editor.
